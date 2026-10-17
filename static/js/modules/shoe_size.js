// 仅展示卖家明确标注的鞋码；旧结果可从标题或描述中读取欧码。
function shoeSizeFromProduct(product) {
    const info = product || {};
    const direct = info.商品鞋码 ?? info.shoe_size ?? info.鞋码;
    if (typeof direct === 'string' || typeof direct === 'number') {
        const value = String(direct).trim();
        if (value && value.length <= 30) {
            return /^(?:3\d|4\d|50)(?:\.5)?$/.test(value) ? `${value} 码` : value;
        }
    }

    const text = [info.商品标题, info.title, info.商品描述, info.description]
        .filter(value => typeof value === 'string').join(' ').slice(0, 900);
    const number = '(?:3\\d|4\\d|50)(?:\\.5)?';
    const labelled = text.match(new RegExp(`(?:鞋码|尺码|码数|欧码|EU(?:R)?(?:\\s*size)?)\\s*[:：]?\\s*(${number}(?:\\s*[-~～至到/、]\\s*${number})?)(?!\\d)`, 'i'));
    if (labelled) return `${labelled[1].replace(/\s+/g, '')} 码`;
    const usUk = text.match(/\b(?:US|UK)\s*(?:[3-9]|1[0-6])(?:\.5)?(?!\d)/i);
    if (usUk) return usUk[0].replace(/\s+/g, ' ');
    const suffixed = text.match(new RegExp(`(?<![A-Za-z0-9])(${number})\\s*码(?!\\d)`, 'i'));
    return suffixed ? `${suffixed[1]} 码` : '';
}
