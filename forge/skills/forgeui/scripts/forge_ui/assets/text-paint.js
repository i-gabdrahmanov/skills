/* Диагностика PNG в пустой вкладке. Храним исходник, читаем полосами даже длинный блок. */
(async function (encoded) {
  async function decode(data) {
    const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0));
    return createImageBitmap(new Blob([bytes], {type: "image/png"}));
  }
  const original = await decode(encoded);
  const canvas = document.createElement("canvas");
  canvas.width = original.width;
  canvas.height = Math.min(128, original.height);
  const ctx = canvas.getContext("2d", {willReadFrequently: true});
  ctx.globalCompositeOperation = "copy";
  function pixels(image, y, h) {
    ctx.drawImage(image, 0, y, image.width, h, 0, 0, image.width, h);
    return new Uint32Array(ctx.getImageData(0, 0, image.width, h).data.buffer);
  }
  window.changedRegions = async function (data, boxes) {
    const other = await decode(data);
    try {
      if (other.width !== original.width || other.height !== original.height) return null;
      const rows = boxes.map(() => 0), area = boxes.map(() => 0), changed = boxes.map(() => false);
      for (let y = 0; y < original.height; y += canvas.height) {
        const h = Math.min(canvas.height, original.height - y);
        let a, b;
        boxes.forEach(([left, top, right, bottom], i) => {
          left = Math.max(0, left);
          right = Math.min(original.width, right);
          if (bottom <= y || top >= y + h) return;
          if (!a) { a = pixels(original, y, h); b = pixels(other, y, h); }
          for (let row = Math.max(top, y); row < Math.min(bottom, y + h); ++row) {
            const offset = (row - y) * original.width;
            const before = area[i];
            for (let j = offset + left; j < offset + right; ++j) {
              if (a[j] === b[j]) continue;
              changed[i] = true;
              // Слабый след от полупрозрачного слоя не доказывает видимость.
              // Считаем только пиксели с заметным отличием хотя бы в одном канале.
              const p = a[j], q = b[j];
              if (Math.max(Math.abs((p & 255) - (q & 255)),
                           Math.abs(((p >>> 8) & 255) - ((q >>> 8) & 255)),
                           Math.abs(((p >>> 16) & 255) - ((q >>> 16) & 255))) >= 32) ++area[i];
            }
            if (area[i] > before) ++rows[i];
          }
        });
      }
      // Для проверки стабильности достаточно любого отличия. Для графем
      // разреженная или обрезанная отрисовка требует проверки по снимку.
      return boxes.map((box, i) => {
        if (!changed[i]) return 0;
        if (box.length === 4) return 1;
        const [, , , , height, width] = box;
        return height > 0 && width > 0 && rows[i] >= height * 0.7 && area[i] >= height * width * 0.06 ? 1 : -1;
      });
    } finally { other.close(); }
  };
  let first;
  for (let y = 0; y < original.height; y += canvas.height) {
    const stripe = pixels(original, y, Math.min(canvas.height, original.height - y));
    if (y === 0) first = stripe[0];
    for (const pixel of stripe) if (pixel !== first) return false;
  }
  return true;
})
