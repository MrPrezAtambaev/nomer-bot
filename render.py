"""Карточка номера как Telegram-виджет (HTML) и как картинка (PNG, запасной вид)."""
import datetime as dt
import html
import io
import os
import re
import zlib

from card import dm

CSS = (
    '<style>'
    'body{margin:0;padding:12px 14px 8px;font:14px/1.35 system-ui}'
    '.p{display:flex;width:264px;max-width:100%;height:58px;margin:0 auto;box-sizing:border-box;'
    'border:3px solid #111;border-radius:9px;background:#fff;color:#111;font-weight:700}'
    '.r{width:46px;border-right:2px solid #111;display:flex;flex-direction:column;align-items:center;'
    'justify-content:center;line-height:1}'
    '.r b{font-size:19px}'
    '.r span{font-size:10px;margin-top:4px;display:flex;align-items:center;gap:3px}'
    '.r i{width:15px;height:10px;border-radius:1px;background:radial-gradient(circle,#ffd200 0 2.6px,#e8112d 3.2px)}'
    '.n{flex:1;display:flex;align-items:center;justify-content:center;gap:12px;font-size:34px;letter-spacing:3px}'
    '.h{margin:10px 0 3px;font-weight:600;font-size:15px}'
    '.s{color:var(--tg-theme-hint-color);font-size:13px}'
    '.g{color:light-dark(#1a8f5c,#3ccf8e)}.o{color:light-dark(#c2600a,#f0903a)}'
    '.d{color:light-dark(#c9302c,#ef5b56)}.l{color:var(--tg-theme-link-color)}'
    'svg{display:block;width:100%;margin:10px 0 4px}'
    '.f{fill:var(--tg-theme-hint-color)}.a{fill:var(--tg-theme-link-color)}'
    '.c{fill:var(--tg-theme-bg-color);stroke:var(--tg-theme-link-color);stroke-width:1.5;stroke-dasharray:2 2}'
    '.e{fill:light-dark(#1a8f5c,#3ccf8e)}.b{stroke:var(--tg-theme-hint-color);stroke-width:1.5}'
    '.m{stroke:var(--tg-theme-text-color);stroke-width:1.5}'
    'text{font-size:9px;fill:var(--tg-theme-hint-color)}text.e{fill:light-dark(#1a8f5c,#3ccf8e)}'
    '.t{display:flex;gap:8px;font-size:13px;padding:2px 0;font-variant-numeric:tabular-nums}'
    '.t b{min-width:92px;font-weight:600}'
    '</style>'
)
TONE = {'good': 'g', 'warn': 'o', 'bad': 'd', 'link': 'l', 'hint': 's', 'text': ''}


def _scale(tl, now, x0, x1):
    ds = [x['d'] for x in tl]
    lo, hi = min(ds), max(ds)
    span = (hi - lo).total_seconds() or 1
    pos = lambda d: x0 + (x1 - x0) * (d - lo).total_seconds() / span
    today = pos(now) if lo <= now <= hi else None
    return pos, today, lo, hi


def _svg(c, now):
    tl = c['tl']
    if len(tl) < 2:
        return ''
    pos, today, lo, hi = _scale(tl, now, 10, 290)
    out = ['<svg viewBox="0 0 300 34"><path d="M10 11H290" class="b"/>']
    if today is not None:
        out.append('<path d="M%.0f 3V19" class="m"/>' % today)
        if 50 < today < 250:
            out.append('<text x="%.0f" y="31" text-anchor="middle">сегодня</text>' % today)
    for x in tl:
        cls, r = {'fail': ('f', 3.5), 'plan': ('a', 5), 'fc': ('c', 4), 'rel': ('e', 6)}[x['k']]
        out.append('<circle cx="%.0f" cy="11" r="%s" class="%s"/>' % (pos(x['d']), r, cls))
    out.append('<text x="10" y="31">%s</text>' % dm(lo, now))
    last = tl[-1]
    out.append('<text x="290" y="31" text-anchor="end"%s>%s</text>'
               % (' class="e"' if last['k'] == 'rel' else '', dm(hi, now)))
    out.append('</svg>')
    return ''.join(out)


def widget(c, now):
    """HTML виджета. -> (html, сжатый размер в байтах)."""
    e = html.escape
    d3, l3 = c['sym'][:3], c['sym'][3:]
    out = [CSS,
           '<div class="p"><div class="r"><b>%s</b><span><i></i>KG</span></div>'
           '<div class="n"><span>%s</span><span>%s</span></div></div>' % (c['region'], d3, l3),
           '<div class="h %s">%s</div>' % (TONE[c['tone']], e(c['head']))]
    out += ['<div class="s">%s</div>' % e(x) for x in c['sub']]
    if c['warn']:
        out.append('<div class="s o">%s</div>' % e(c['warn']))
    out.append(_svg(c, now))
    for a, b, tone in c['rows']:
        cls = TONE.get(tone, '')
        out.append('<div class="t"><b%s>%s</b><span class="%s">%s</span></div>'
                   % ((' class="%s"' % cls) if tone in ('good', 'warn') else '', e(a),
                      cls if tone != 'text' else '', e(b)))
    doc = ''.join(out)
    return doc, len(zlib.compress(doc.encode('utf-8'), 9))


# ---------- PNG ----------

_FONTS = {}
# Шрифт номера — «Euro Plate», им рисует портал. Файла в репозитории нет (© Andy Hoppe, All Rights Reserved): бот
# при запуске кладёт его в data/ с самого портала (bot.plate_font) и ставит путь первым в этот список.
PLATE_FONTS = ['/System/Library/Fonts/Supplemental/DIN Condensed Bold.ttf',
               '/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf',
               '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf']
BOLD_FONTS = ['/System/Library/Fonts/Supplemental/Arial Bold.ttf',
              '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf']
TEXT_FONTS = ['/System/Library/Fonts/Supplemental/Arial.ttf',
              '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf']
COL = {'good': '#1a8f5c', 'warn': '#c2600a', 'bad': '#c9302c', 'link': '#2a78d6', 'hint': '#707579', 'text': '#111111'}


def _font(paths, size):
    from PIL import ImageFont
    key = (tuple(paths), size)
    if key not in _FONTS:
        f = None
        for p in paths:
            if os.path.exists(p):
                f = ImageFont.truetype(p, size)
                break
        _FONTS[key] = f or ImageFont.load_default(size)
    return _FONTS[key]


INK = '#363636'      # цвет знака на портале


def _flag(im, x, y, h):
    """Флаг Кыргызстана высотой h в точке (x, y) — по flag.svg портала (250×150): солнце с 40 лучами и тундук."""
    from PIL import Image, ImageChops, ImageDraw
    k = 8                                          # рисуем крупно и уменьшаем — так края сглажены
    s = h * k / 150.0
    W, H = round(250 * s), round(150 * s)
    f = Image.new('RGB', (W, H), '#e8112d')
    d = ImageDraw.Draw(f)
    cx, cy = W / 2, H / 2
    import math
    for i in range(40):                            # лучи: от радиуса 27 до 45 в единицах svg
        a = math.radians(i * 9)
        pt = lambda r, da: (cx + r * s * math.sin(a + da), cy - r * s * math.cos(a + da))
        d.polygon([pt(26, -0.075), pt(45, 0), pt(26, 0.075)], fill='#ffef00')
    circ = lambda x0, y0, r: (cx + (x0 - r) * s, cy + (y0 - r) * s, cx + (x0 + r) * s, cy + (y0 + r) * s)
    d.ellipse(circ(0, 0, 27), fill='#e8112d')
    d.ellipse(circ(0, -1.5, 22.5), fill='#ffef00')
    # тундук: три дуги с каждой стороны, внутри круга радиуса 25
    band = Image.new('L', (W, H), 0)
    b = ImageDraw.Draw(band)
    for sx in (1, -1):
        for x0, r0, r1 in ((14.7, 36.3, 37.8), (17.7, 33.9, 35.3)):
            b.ellipse(circ(sx * x0, 18, r1), outline=255, width=max(1, round((r1 - r0) * s)))
        b.ellipse(circ(sx * 20.7, 18, 33.05), outline=255, width=max(1, round(1.25 * s)))
    disc = Image.new('L', (W, H), 0)
    ImageDraw.Draw(disc).ellipse(circ(0, 0, 25), fill=255)
    f.paste('#e8112d', (0, 0), ImageChops.multiply(band, disc))
    f = f.resize((round(250 * h / 150), h), Image.LANCZOS)
    im.paste(f, (round(x), round(y)))


def _zero(font):
    """Цифра 0 без черты справа сверху: левую половину знака отражаем вправо. -> маска 'L' и сдвиг (dx, dy) от линии."""
    from PIL import Image, ImageDraw, ImageOps
    l, t, r, b = font.getbbox('0', anchor='ls')
    m = Image.new('L', (r - l, b - t), 0)
    ImageDraw.Draw(m).text((-l, -t), '0', font=font, fill=255, anchor='ls')
    half = m.size[0] // 2
    m.paste(ImageOps.mirror(m.crop((0, 0, half, m.size[1]))), (m.size[0] - half, 0))
    return m, l, t


def plate(region, sym, width, name=None, o0=False):
    """Номерной знак как на портале (класс lp-one-line: 520×112 в CSS). -> картинка RGB шириной width.

    name — именной номер (LEXUS, VIP 01): цифры крупно, буквы мельче, как у обычного; o0 — буква O в виде цифры 0
    без черты (человек выбирает кнопкой).
    """
    from PIL import Image, ImageDraw
    k = width / 520.0 * 3                          # в три раза крупнее, потом уменьшаем — края сглажены
    px = lambda v: round(v * k)
    im = Image.new('RGB', (px(520), px(112)), '#ffffff')
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, px(520) - 1, px(112) - 1), px(7), outline=INK, width=max(1, px(1)))
    d.rounded_rectangle((px(3), px(3), px(517) - 1, px(109) - 1), px(6), outline=INK, width=px(2))
    d.rectangle((px(145), px(5), px(147) - 1, px(107)), fill=INK)

    def fit(text, size, room):                     # чужой шрифт шире — уменьшаем, чтобы влез
        f = _font(PLATE_FONTS, px(size))
        w = d.textlength(text, font=f)
        return f if w <= px(room) else _font(PLATE_FONTS, max(8, int(px(size) * px(room) / w)))

    def cap(f):                                    # высота заглавных у шрифта
        return -f.getbbox('0', anchor='ls')[1]

    # регион: цифры сверху, под ними флаг и KG
    f = fit(region, 66, 86)
    d.text((px(75), px(39) + cap(f) / 2), region, font=f, fill=INK, anchor='ms')
    fk = fit('KG', 36, 40)
    wk, wf, gap = d.textlength('KG', font=fk), px(26) * 250 / 150, px(7)
    x = px(75) - (wf + gap + wk) / 2
    d.text((x + wf + gap, px(98)), 'KG', font=fk, fill=INK, anchor='ls')
    _flag(im, x, px(98) - cap(fk), round(cap(fk)))

    if name:
        # как у обычного номера: цифры крупно (104), буквы мельче (86), на одной линии; пробел — зазор 10
        runs = re.findall(r'\d+|O|[^\dO ]+| +' if o0 else r'\d+|[^\d ]+| +', name)
        room = px(368 - 24)

        def lay(z):
            fd, fl = _font(PLATE_FONTS, int(px(104) * z)), _font(PLATE_FONTS, int(px(86) * z))
            parts = [(r, None if r[0] == ' ' else fd if r[0].isdigit() or (o0 and r == 'O') else fl) for r in runs]
            return fd, fl, parts, [px(12) * z if f is None else d.textlength('0' if r == 'O' and o0 else r, font=f)
                                   for r, f in parts]

        fd, fl, parts, ws = lay(1)
        if sum(ws) > room:              # длинный — уменьшаем всё вместе, пропорция цифр и букв остаётся
            fd, fl, parts, ws = lay(room / sum(ws))
        tall = fd if any(f is fd for _, f in parts) else fl
        x, base = px(331) - sum(ws) / 2, px(56) + cap(tall) / 2
        for (r, f), w in zip(parts, ws):
            if o0 and r == 'O':
                m, dx, dy = _zero(f)
                im.paste(INK, (round(x + dx), round(base + dy)), m)
            elif f is not None:
                d.text((x, base), r, font=f, fill=INK, anchor='ls')
            x += w
        return im.resize((round(width), round(width * 112 / 520)), Image.LANCZOS)

    # цифры крупно, буквы мельче, на одной линии; вместе — по центру правой части
    fd, fl = _font(PLATE_FONTS, px(104)), _font(PLATE_FONTS, px(86))
    wd, wl = d.textlength(sym[:3], font=fd), d.textlength(sym[3:], font=fl)
    room = px(368 - 24)
    if wd + px(10) + wl > room:
        z = room / (wd + px(10) + wl)
        fd, fl = _font(PLATE_FONTS, int(px(104) * z)), _font(PLATE_FONTS, int(px(86) * z))
        wd, wl = d.textlength(sym[:3], font=fd), d.textlength(sym[3:], font=fl)
    x = px(331) - (wd + px(10) + wl) / 2
    base = px(56) + cap(fd) / 2
    d.text((x, base), sym[:3], font=fd, fill=INK, anchor='ls')
    d.text((x + wd + px(10), base), sym[3:], font=fl, fill=INK, anchor='ls')
    return im.resize((round(width), round(width * 112 / 520)), Image.LANCZOS)


def name_png(region, name, o0=False, width=900):
    """Именной номер отдельной картинкой: знак на белом поле. -> bytes PNG или None без Pillow. width — ширина
    картинки: 900 — для фото в чате, 2000 — файлом без сжатия (печать, аватарка)."""
    try:
        from PIL import Image
    except ImportError:
        return None
    W, P = width, round(width * 40 / 900)
    pl = plate(region, '', W - 2 * P, name=name, o0=o0)
    im = Image.new('RGB', (W, pl.size[1] + 2 * P), '#ffffff')
    im.paste(pl, (P, P))
    buf = io.BytesIO()
    im.save(buf, 'PNG', optimize=True)
    return buf.getvalue()


def _wrap(draw, text, font, width):
    lines, cur = [], ''
    for w in text.split():
        t = (cur + ' ' + w).strip()
        if draw.textlength(t, font=font) <= width or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    return lines + ([cur] if cur else [])


def png(c, now):
    """Картинка карточки. -> bytes PNG или None, если Pillow не установлен."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    W, P = 900, 56
    fh, fs, fr, frb = _font(BOLD_FONTS, 38), _font(TEXT_FONTS, 30), _font(TEXT_FONTS, 30), _font(BOLD_FONTS, 30)
    probe = ImageDraw.Draw(Image.new('RGB', (10, 10)))
    subs = []
    for x in c['sub'] + (['⚠ ' + c['warn']] if c['warn'] else []):
        subs += [(ln, x.startswith('⚠')) for ln in _wrap(probe, x.replace('⚠ ', '! '), fs, W - 2 * P)]
    has_tl = len(c['tl']) >= 2
    H = P + 170 + 36 + 54 + 42 * len(subs) + (130 if has_tl else 20) + 50 * len(c['rows']) + P - 10
    im = Image.new('RGB', (W, H), '#ffffff')
    d = ImageDraw.Draw(im)

    # номерной знак — как на портале
    pw, ph = 760, round(760 * 112 / 520)
    x0, y0 = (W - pw) // 2, P
    im.paste(plate(c['region'], c['sym'], pw), (x0, y0))

    y = y0 + ph + 36
    d.text((P, y), c['head'], font=fh, fill=COL[c['tone']] if c['tone'] != 'hint' else COL['text'])
    y += 58
    for ln, warn in subs:
        d.text((P, y), ln, font=fs, fill=COL['warn'] if warn else COL['hint'])
        y += 42
    if has_tl:
        y += 30
        from render import _scale as sc
        pos, today, lo, hi = sc(c['tl'], now, P + 14, W - P - 14)
        d.line((P + 14, y, W - P - 14, y), fill='#b9bdc2', width=4)
        if today is not None:
            d.line((today, y - 22, today, y + 22), fill='#111111', width=4)
            if P + 150 < today < W - P - 150:
                d.text((today, y + 46), 'сегодня', font=_font(TEXT_FONTS, 24), fill=COL['hint'], anchor='mm')
        for x in c['tl']:
            cx = pos(x['d'])
            if x['k'] == 'fail':
                d.ellipse((cx - 9, y - 9, cx + 9, y + 9), fill='#9aa0a6')
            elif x['k'] == 'plan':
                d.ellipse((cx - 13, y - 13, cx + 13, y + 13), fill=COL['link'])
            elif x['k'] == 'fc':
                d.ellipse((cx - 11, y - 11, cx + 11, y + 11), fill='#ffffff', outline=COL['link'], width=4)
            else:
                d.ellipse((cx - 16, y - 16, cx + 16, y + 16), fill=COL['good'])
        f_l = _font(TEXT_FONTS, 24)
        d.text((P + 14, y + 46), dm(lo, now), font=f_l, fill=COL['hint'], anchor='lm')
        d.text((W - P - 14, y + 46), dm(hi, now), font=f_l,
               fill=COL['good'] if c['tl'][-1]['k'] == 'rel' else COL['hint'], anchor='rm')
        y += 100
    else:
        y += 20
    for a, b, tone in c['rows']:
        col = COL.get(tone, COL['text'])
        d.text((P, y), a, font=frb, fill=col if tone in ('good', 'warn') else COL['text'])
        d.text((P + 270, y), b, font=fr, fill=col)
        y += 50
    buf = io.BytesIO()
    im.save(buf, 'PNG', optimize=True)
    return buf.getvalue()
