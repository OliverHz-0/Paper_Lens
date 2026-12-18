export function openReview(paperId, pageCount, figure) { // 调框状态只属于本次打开的弹窗。
  const el = (suffix) => document.getElementById("review" + suffix); // 统一定位弹窗控件。
  const dialog = document.getElementById("figureReview"); // 原生弹窗支持键盘关闭。
  const source = el("Source"), image = el("Image"), save = el("Save"); // 缓存常用控件。
  const ctx = source.getContext("2d"); // 在原页位图上绘制框线。
  const initial = { page: figure.page, box: figure.bbox }; // 缺失选区的历史项目从整页开始。
  const history = []; // 撤销栈记录页面及其选区。
  const url = "/api/papers/" + encodeURIComponent(paperId) + "/figure-preview"; // 固定到打开时的论文。
  let current = initial, bitmap, size, anchor, download, task; // 不回写清单或自动裁图。
  const fields = ["左", "上", "右", "下"].map((label, i) => { // 用 PDF 点微调四边。
    const field = document.createElement("input"); // 数值输入支持键盘。
    field.type = "number"; // 避免非数字字符串。
    field.step = "0.5"; // 半点约等于两个高清像素。
    field.onchange = () => { // 每次确认输入只产生一个撤销步骤。
      const box = current.box.slice(); // 保留上一步的边界。
      box[i] = field.valueAsNumber; // 只更新当前边。
      change({ page: current.page, box }); // 与拖动共用校验。
    }; // 数值调整结束。
    const wrap = document.createElement("label"); // 关联可访问名称。
    wrap.append(label + " (pt)", field); // 标注坐标单位。
    return wrap; // 等待一次性替换旧控件。
  }); // 四边控件生成完成。
  el("Edges").replaceChildren(...fields); // 避免重复打开时累积监听器。
  el("Title").textContent = figure.label + (figure.caption ? " · 图注 P" : " · P") + (figure.caption_page || figure.page); // 保留真实图注页。
  el("Reset").textContent = figure.bbox ? "恢复初始框" : "恢复整页"; // 未定位图注时没有自动选区。
  el("Page").replaceChildren(...Array.from({ length: pageCount }, (_, i) => new Option(i + 1, i + 1))); // 页码从一开始。
  el("Page").onchange = () => change({ page: Number(el("Page").value) }); // 换页时不沿用另一页的框。
  el("Undo").onclick = () => render(history.pop()); // 撤销也可跨页。
  el("Reset").onclick = () => change(initial); // 恢复初始框仍可撤销。
  el("Close").onclick = () => dialog.close(); // 与 Esc 共用清理逻辑。
  dialog.onclose = () => { // 关闭时回收图片与请求。
    task?.abort(); // 阻止延迟响应覆盖下一次打开。
    bitmap?.close(); // 释放原页像素。
    URL.revokeObjectURL(download); // 回收下载链接。
    image.removeAttribute("src"); // 不保留上一张预览。
    ctx.clearRect(0, 0, source.width, source.height); // 清空画布。
  }; // 原文件始终不变。
  function draw([left, top, right, bottom]) { // 用页面坐标绘制当前选区。
    ctx.drawImage(bitmap, 0, 0); // 恢复未标注的底图。
    ctx.save(); // 限制绘制变换的作用域。
    ctx.scale(source.width / size[0], source.height / size[1]); // 消除渲染取整带来的偏移。
    ctx.beginPath(); // 建立选区外遮罩。
    ctx.rect(0, 0, ...size); // 覆盖整页。
    ctx.rect(left, top, right - left, bottom - top); // 从遮罩中挖出选区。
    ctx.fillStyle = "rgba(20,28,40,.26)"; // 边界外仍能对照原文。
    ctx.fill("evenodd"); // 保留选区原色。
    ctx.strokeStyle = "#0075de"; // 沿用阅读器蓝色。
    ctx.lineWidth = 2; // 高亮裁剪边缘。
    ctx.strokeRect(left, top, right - left, bottom - top); // 不写入导出图像。
    ctx.restore(); // 恢复位图坐标。
  } // 框线绘制结束。
  function point(event) { // 客户端坐标转换为页面点坐标。
    const rect = source.getBoundingClientRect(); // 每次读取实际缩放尺寸。
    const ratios = [(event.clientX - rect.left) / rect.width, (event.clientY - rect.top) / rect.height]; // 归一化位置。
    return ratios.map((v, i) => Math.min(1, Math.max(0, v)) * size[i]); // 拖出画布时限制到页边。
  } // 坐标转换结束。
  function boxAt(event) { // 任意方向拖动都得到正向矩形。
    const [x, y] = point(event); // 当前指针位置。
    return [Math.min(x, anchor[0]), Math.min(y, anchor[1]), Math.max(x, anchor[0]), Math.max(y, anchor[1])]; // 左上至右下。
  } // 生成矩形结束。
  source.onpointerdown = (event) => { // 鼠标与触控共用开始事件。
    if (!bitmap || event.button !== 0 || !event.isPrimary) return; // 只接受主指针。
    source.setPointerCapture(event.pointerId); // 在画布外也能完成拖动。
    anchor = point(event); // 保存起点。
  }; // 开始框选结束。
  source.onpointermove = (event) => { if (anchor && event.isPrimary) draw(boxAt(event)); }; // 拖动期间只画框。
  source.onpointercancel = () => { anchor = null; draw(current.box); }; // 取消手势不改变选区。
  source.onpointerup = (event) => { // 松开后再请求高清预览。
    if (!anchor || !event.isPrimary) return; // 忽略非框选操作。
    const box = boxAt(event); // 取完成后的范围。
    anchor = null; // 结束拖动。
    change({ page: current.page, box }); // 提交一次变更。
  }; // 框选完成。
  function change(next) { // 统一记录可撤销的操作。
    if (next.box && next.page === current.page && size) { // 仅在本页尺寸已知时做前端校验。
      const [x, y, r, b] = next.box; // 四个边界坐标。
      if (!(x >= 0 && y >= 0 && r <= size[0] && b <= size[1] && r - x >= 3 && b - y >= 3)) { // 不接收越界或空框。
        draw(current.box); // 恢复上一次有效框。
        fields.forEach((label, i) => label.lastChild.value = current.box[i]); // 回填合法值。
        el("Status").textContent = "请在原页内选取宽高至少 3 pt 的矩形。"; // 说明修正方式。
        return; // 不增加撤销记录。
      } // 本页校验结束。
    } // 切换页面时由服务端验证。
    if (current.box) history.push(current); // 跳过尚未加载的页面。
    render(next); // 异步更新原页和预览。
  } // 变更处理结束。
  async function render(next) { // 只显示最后一次操作的响应。
    task?.abort(); // 快速切换时取消旧请求。
    task = new AbortController(); // 当前渲染独立的取消信号。
    const { signal } = task; // 回调只检查自身信号。
    const request = (bbox) => fetch(url, { // 服务端只返回内存中的 PNG。
      method: "POST", signal, headers: { "Content-Type": "application/json" }, // 发送只读渲染参数。
      body: JSON.stringify({ page: next.page, bbox }), // 不指定框表示整页。
    }).then(async (response) => { // 统一处理两种分辨率。
      if (!response.ok) throw new Error((await response.json()).error); // 显示服务端拒绝原因。
      return response; // 保留页面尺寸响应头。
    }); // 请求封装结束。
    save.disabled = true; // 防止下载旧选区。
    image.hidden = true; // 不展示过期图像。
    el("Status").textContent = "正在渲染…"; // 提示等待。
    el("Page").value = next.page; // 同步撤销和重置后的页码。
    el("Undo").disabled = !history.length; // 栈为空时禁止撤销。
    try { // 渲染失败仍可换页重试。
      if (!bitmap || current.page !== next.page) { // 同页调整只渲染选区。
        bitmap?.close(); // 释放旧页面。
        bitmap = size = anchor = null; // 加载前禁止交互。
        source.hidden = true; // 隐藏旧原页。
        fields.forEach((label) => label.lastChild.disabled = true); // 等待新尺寸。
        const page = await request(); // 获取整页预览。
        const decoded = await createImageBitmap(await page.blob()); // 解码为可重绘的位图。
        if (signal.aborted) return decoded.close(); // 丢弃延迟响应。
        bitmap = decoded; // 复用本页图像。
        size = JSON.parse(page.headers.get("X-Page-Size")); // 精确 PDF 点尺寸。
        source.width = bitmap.width; // 画布与原页像素一致。
        source.height = bitmap.height; // 纵横比不变。
        source.hidden = false; // 启用框选。
      } // 页面准备完成。
      current = { page: next.page, box: next.box || [0, 0, ...size] }; // 新页面从全页开始。
      draw(current.box); // 在原页标出当前范围。
      fields.forEach(({ lastChild: input }, i) => { // 更新四边输入。
        input.value = Number(current.box[i].toFixed(2)); // 仅显示时舍入。
        input.disabled = false; // 允许微调。
      }); // 同步完成。
      const blob = await (await request(current.box)).blob(); // 再按 300 dpi 渲染选区。
      if (signal.aborted) return; // 丢弃已过期的选区。
      URL.revokeObjectURL(download); // 回收上一次预览。
      image.src = download = URL.createObjectURL(blob); // 下载与预览使用同一份 PNG。
      await image.decode(); // 等待真实像素尺寸。
      if (signal.aborted) return; // 不在新请求中解锁旧文件。
      image.hidden = save.disabled = false; // 预览成功后可另存。
      el("Status").textContent = `${image.naturalWidth} × ${image.naturalHeight} px · 仅下载副本，原图与论文不变。`; // 明示保存范围。
    } catch (error) { // 错误不影响原始图表。
      if (!signal.aborted) el("Status").textContent = error.message; // 主动取消时不报错。
    } // 请求处理结束。
  } // 渲染流程结束。
  image.classList.remove("actual"); // 每次从适应窗口开始。
  el("Zoom").textContent = "原始像素"; // 初始化缩放按钮。
  el("Zoom").onclick = () => { // 已下载的位图可无损查看。
    el("Zoom").textContent = image.classList.toggle("actual") ? "适应窗口" : "原始像素"; // 切换到一比一显示。
  }; // 缩放不改变边界。
  save.onclick = () => { // 浏览器下载独立副本。
    const link = document.createElement("a"); // 无需服务端写权限。
    link.download = `${paperId}-${figure.id || figure.label}-p${current.page}-${Date.now()}.png`; // 独立文件名避免冲突。
    link.href = download; // 复用核对过的高清结果。
    link.click(); // 交给浏览器保存。
  }; // 保存完成。
  dialog.showModal(); // 锁定背景交互。
  render(initial); // 加载初始裁图。
} // 关闭后状态可回收。
