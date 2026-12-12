"""Списки номеров, сгруппированно: серия целиком (одни буквы), её перестановки и все номера с одними цифрами."""
import collections
import datetime as dt
import html
import itertools
import re
from concurrent.futures import ThreadPoolExecutor

import card
import forecast
import srs

# Цифры, которые продаются через аукцион (прайс-лист портала). Бот сам перечитывает прайс раз в неделю.
AUCTION_DIGITS = ('001 777 888 999 111 222 333 444 555 666 007 100 200 300 400 500 600 700 800 900 '
                  '002 003 004 005 006 008 009 010 020 030 040 050 060 070 080 090 460 470 570').split()
# Стартовые цены аукционных цифр — три колонки прайс-листа (СӨА, СӨА + БТӨА, СӨА + АТӨА; 08.12.2026). У каждого номера
# своя из трёх. Без аукциона номер продаётся за 80% своей, через 6 месяцев после выхода — за 50%.
AUCTION_START = {d: list(p) for ds, p in [
    ('001 777 888 999', (50000, 80000, 62000)), ('111 222 333 444 555 666', (30000, 60000, 42000)),
    ('007 100 200 300 400 500 600 700 800 900', (20000, 50000, 32000)),
    ('002 003 004 005 006 008 009 010 020 030 040 050 060 070 080 090 460 470 570', (10000, 40000, 22000))]
    for d in ds.split()}
RECENT = 8      # за сколько дней смотрим несостоявшиеся торги: дольше номер между торгами не ждёт
NEAR = 14       # в списке по цифрам торги на ближайшие столько дней идут по дням, дальние — пачкой за месяц
PER_ROW = 30    # номеров в строке: в сообщении Telegram нажимаются только первые 100 команд


def fetch_price_table():
    """Первая таблица прайс-листа портала: аукционные цифры и их стартовые цены. -> {цифры: [цены]} или None."""
    page = srs._get('/prices.xhtml')
    tabs = re.findall(r'<table.*?</table>', page, re.S)
    if not tabs:
        return None
    out = {}
    for tr in re.findall(r'<tr.*?</tr>', tabs[0], re.S):
        cells = [html.unescape(re.sub(r'<[^>]+>', ' ', c)).strip() for c in re.findall(r'<td.*?</td>', tr, re.S)]
        if cells and re.fullmatch(r'(\d{3}[,\s]*)+', cells[0]):
            prices = [x for x in map(srs._num, cells[1:]) if x]
            out.update({d: prices for d in re.findall(r'\d{3}', cells[0])})
    return out if 20 <= len(out) <= 80 and all(out.values()) else None


def _pages(region, syms, threads=4):
    def one(sym):
        try:
            return srs.fetch_plate(region, sym, timeout=15, tries=2)
        except Exception:
            return None

    with ThreadPoolExecutor(threads) as ex:
        return list(ex.map(srs.carry(one), syms))


def _blank(free):
    return {'msg': None, 'free': dict(free), 'auc': [], 'wait': [], 'idle': [], 'booked': [],
            'sold': 0, 'none': 0, 'err': 0}


def _sort(pages, now, out, part):
    """Разложить страницы номеров по группам. part — чем номер отличается от соседей по списку: цифры или буквы."""
    for p in pages:
        if p is None or not p['ok']:
            out['err'] += 1
            continue
        c = card.build(p, now)
        d, st = part(p['sym']), p['status']
        if p['type'] == 'auction' and st == 'in_auction':
            nxt = min((srs.ts(a['at']) for a in p['auctions'] if a['st'] == 'planned'), default=None)
            v2 = any((a['verif'] or 0) >= 2 for a in p['auctions'] if a['st'] == 'planned')
            out['auc'].append({'d': d, 'start': p['price'], 'at': nxt, 'rel': c['rel'], 'v2': v2})
        elif p['type'] == 'auction' and st == 'waiting':
            last = bool(c['rel']) and not any(x['k'] in ('fc', 'plan') for x in c['tl'])
            out['wait'].append({'d': d, 'start': p['price'], 'np': c['np'], 'rel': c['rel'], 'last': last})
        elif p['type'] == 'auction' and st == 'free':
            # статус «Бош», но номер аукционный: торги по нему ещё не начинались, без аукциона его не купить
            out['idle'].append({'d': d, 'start': p['price']})
        elif st == 'booked':
            b = max(p['bookings'], key=lambda b: srs.ts(b['at'])) if p['bookings'] else None
            out['booked'].append({'d': d, 'price': p['price2'] or p['price'], 'due': srs.ts(b['due']) if b else None})
        elif st == 'free':
            out['free'][p['sym']] = p['price2'] or p['price']
        elif st == 'sold':
            out['sold'] += 1
        else:
            out['none'] += 1


def partial(free):
    """Свободные уже есть, аукционные ещё читаются: fmt покажет свободные и строку «дочитываю»."""
    return dict(_blank(free), partial=True)


def collect(region, series, now, digits=None, part=lambda sym: sym[:3], on_free=None):
    """Собрать серию: список свободных + страницы аукционных цифр. -> dict с группами или {'msg': ...}.
    on_free(partial(...)) — зовём, как только пришли свободные: человеку их можно показать сразу, а 38 страниц
    аукционных цифр — ещё секунд десять."""
    digits = digits or AUCTION_DIGITS
    probe = srs.fetch_plate(region, digits[0] + series, timeout=15, tries=2)
    if not probe['ok']:
        return {'msg': probe['msg']}
    free = srs.fetch_free(region, '', series)
    if on_free:
        on_free(partial(free))
    todo = [d + series for d in digits[1:] if d + series not in free]
    out = _blank(free)
    _sort(([probe] if digits[0] + series not in free else []) + _pages(region, todo), now, out, part)
    return out


def perms(letters):
    """Все серии из тех же букв: VVY -> VVY VYV YVV. Сама серия — первой."""
    return [letters] + sorted({''.join(x) for x in itertools.permutations(letters)} - {letters})


def collect_perms(region, letters, now, digits=None):
    """Серии из тех же букв в одном списке. Номера в группах — целиком (цифры и буквы). -> dict, как у серии.

    Каждая серия — около 40 запросов, поэтому шесть перестановок (три разные буквы) — около минуты.
    """
    out = _blank({})
    out['bad'] = []
    for ser in perms(letters):
        one = collect(region, ser, now, digits, part=lambda sym: sym)
        if one.get('msg'):                          # запрещённое сочетание — пропускаем, но называем
            out['bad'].append(ser)
            continue
        out['free'].update(one['free'])
        for k in ('auc', 'wait', 'idle', 'booked'):
            out[k] += one[k]
        for k in ('sold', 'none', 'err'):
            out[k] += one[k]
    if len(out['bad']) == len(perms(letters)):
        return {'msg': 'Все перестановки — запрещённые сочетания букв.'}
    return out


def collect_digits(region, digits, now, on_free=None):
    """Собрать все номера с одними цифрами. -> dict с теми же группами, что у серии.

    Перебрать 17 тысяч серий нельзя, поэтому источник — списки портала: свободные, забронированные и назначенные
    торги. Страницы открываем только тем, чьи торги сорвались за последние дни: это номера между торгами
    и те, что вот-вот выйдут без аукциона. Аукционных номеров, по которым торгов ещё не было, в списках нет.
    """
    with ThreadPoolExecutor(3) as ex:
        # свободные и забронированные — в одном потоке: это одна сессия портала, второй список стоит один запрос
        f_sale = ex.submit(srs.carry(lambda: (srs.fetch_free(region, digits),
                                              srs.fetch_free(region, digits, '', 'booked'))))
        f_fail = ex.submit(srs.carry(srs.fetch_auctions), region, digits, '', srs.AUC_FAILED,
                           now - dt.timedelta(days=RECENT))
        f_plan = ex.submit(srs.carry(srs.fetch_auctions), region, digits)
        free, booked = f_sale.result()
        if on_free:             # свободные — за секунду-две, назначенные торги у 777 — до полуминуты
            on_free(partial(free))
        plan = {a['sym']: a for a in f_plan.result()}
        failed = f_fail.result()
    out = _blank(free)
    todo = sorted(set(booked) | {a['sym'] for a in failed} - set(plan) - set(free))
    pages = _pages(region, todo)
    _sort(pages, now, out, lambda sym: sym[3:])
    out['sold'] = out['none'] = 0       # это случайная выборка за неделю, а не счёт по всем номерам
    read = {p['sym'] for p in pages if p and p['ok']}
    out['booked'] += [{'d': sym[3:], 'price': price, 'due': None} for sym, price in booked.items() if sym not in read]
    have = {x['d'] for x in out['auc']}
    out['auc'] += [{'d': sym[3:], 'start': a['start'], 'at': a['at'], 'rel': None, 'v2': a['verif'] >= 2}
                   for sym, a in plan.items() if sym[3:] not in have]
    return out


def _by(items, key):
    g = collections.defaultdict(list)
    for x in items:
        g[key(x)].append(x)
    return g


def _rows(price, cmds):
    return ['  <b>%s</b>: %s' % (card.money(price), ' '.join(cmds[i:i + PER_ROW])) for i in range(0, len(cmds), PER_ROW)]


def fmt(region, key, data, now):
    """Текст списка для Telegram (HTML): key — три буквы серии, три буквы со звёздочкой (все перестановки) или три
    цифры. Номера — командами: нажал и получил карточку."""
    by_digits, perm = key.isdigit(), key.endswith('*')
    if perm:                                        # в группах номера целиком, по сериям: VVY, потом VYV…
        cmd, part, order = (lambda x: card.pcmd(region, x)), (lambda sym: sym), (lambda x: (x[3:], x))
    elif by_digits:
        cmd, part, order = (lambda x: card.pcmd(region, key + x)), (lambda sym: sym[3:]), (lambda x: x)
    else:
        cmd, part, order = (lambda x: card.pcmd(region, x + key)), (lambda sym: sym[:3]), (lambda x: x)
    row = lambda price, ds: _rows(price, [cmd(d) for d in sorted(ds, key=order)])
    desc = lambda v: -(v or 0)
    name = 'Перестановки %s' % key[:3] if perm else '%s %s' % ('Цифры' if by_digits else 'Серия', key)
    out = ['<b>%s</b> · %s %s' % (name, region, srs.REGIONS.get(region, ''))]
    if perm:
        out.append('Серии: ' + ' '.join(card.scmd(region, x) for x in perms(key[:3]) if x not in data.get('bad', ())))
    if data.get('msg'):
        return '\n'.join(out) + '\n' + html.escape(data['msg'])
    free, auc, wait, idle, booked = data['free'], data['auc'], data['wait'], data['idle'], data['booked']
    if free:
        out.append('\n🟢 <b>Свободны без аукциона — %d</b>, сом' % len(free))
        g = _by(free.items(), lambda kv: kv[1])
        for price in sorted(g, reverse=True):
            out += row(price, [part(sym) for sym, _ in g[price]])
    if data.get('partial'):
        out.append('%s\n⏳ <i>Номера на торгах и между торгами — дочитываю, это ещё %s…</i>' % (
            '' if free else '\nСвободных без аукциона нет.',
            'до минуты' if by_digits else '10–15 секунд'))
        return '\n'.join(out)
    if auc:
        out.append('\n🔨 <b>На аукционе — %d</b>, старт в сомах' % len(auc))
        far = now.date() + dt.timedelta(days=NEAR) if by_digits else dt.date.max

        def group(x):       # -> (день, дальние торги пачкой?, прогноз выхода)
            day = x['at'].date() if x['at'] else dt.date.max
            if far < day < dt.date.max:
                return max(day.replace(day=1), far), True, dt.date.max
            return day, False, x['rel'] or dt.date.max

        g = _by(auc, group)
        for day, pack, rel in sorted(g):
            items = g[(day, pack, rel)]
            if pack:
                lo, hi = min(x['at'] for x in items), max(x['at'] for x in items)
                head = 'Торги %s' % card.dm(lo, now) + (' – %s' % card.dm(hi, now) if hi.date() != lo.date() else '')
            else:
                head = 'Торги %s' % card.dm(day, now) if day != dt.date.max else 'Торги идут'
            if rel != dt.date.max:
                head += ' → без аукциона ≈ %s' % card.dm(rel, now)
            out.append(head)
            gp = _by(items, lambda x: x['start'])
            for price in sorted(gp, key=desc):
                out += _rows(price, [cmd(x['d']) + (' ⚠' if x['v2'] else '')
                                     for x in sorted(gp[price], key=lambda x: order(x['d']))])
    if wait:
        out.append('\n⏳ <b>Между торгами — %d</b>' % len(wait))
        # у цифр таких номеров десятки, и прогноз у каждого свой — по датам делим только тех, кто уже выходит
        g = _by(wait, lambda x: (not x['last'], (x['rel'] if x['last'] or not by_digits else None) or dt.date.max))
        for notlast, rel in sorted(g):
            items = g[(notlast, rel)]
            if not notlast:
                out.append('Выйдут без аукциона %s в 00:00, цена в сомах' % card.dm(rel, now))
                gp = _by(items, lambda x: x['np'])
            else:
                head = 'Новые торги назначат в понедельник %s' % card.dm(forecast.next_mon(now.date()), now)
                if rel != dt.date.max:
                    head += ' → без аукциона ≈ %s' % card.dm(rel, now)
                out.append(head + ', старт в сомах')
                gp = _by(items, lambda x: x['start'])
            for price in sorted(gp, key=desc):
                out += row(price, [x['d'] for x in gp[price]])
    if idle:
        out.append('\n⚪ <b>Аукционные, торги ещё не начались — %d</b>, старт в сомах' % len(idle))
        gp = _by(idle, lambda x: x['start'])
        for price in sorted(gp, key=desc):
            out += row(price, [x['d'] for x in gp[price]])
    if booked:
        out.append('\n🟠 <b>Забронированы — %d</b>' % len(booked))
        out += ['  %s — %s сом, оплата до %s' % (cmd(x['d']), card.money(x['price']),
                                              card.dm(x['due'], now, True) if x['due'] else '?') for x in booked]
    if not (free or auc or wait or idle or booked):
        out.append('\nСвободных и аукционных номеров %s сейчас нет.' % (
            'с этими цифрами' if by_digits else 'в этих сериях' if perm else 'в этой серии'))
    tail = []
    if data['sold']:
        tail.append('продано аукционных: %d' % data['sold'])
    if data['none']:
        tail.append('не выставлены: %d' % data['none'])
    if data['err']:
        tail.append('не открылись: %d' % data['err'])
    if tail:
        out.append('\n' + ' · '.join(tail).capitalize())
    if data.get('bad'):
        out.append(('' if tail else '\n') + 'Запрещённые сочетания букв: %s' % ' '.join(data['bad']))
    notes = []
    if auc or idle or any(x['last'] is False for x in wait):
        notes.append('Без аукциона цена на 20% ниже старта.')
    if idle:
        notes.append('⚪ — номер продаётся только с торгов, а их по нему ещё не назначали: без аукциона его не купить.')
    if any(x['v2'] for x in auc):
        notes.append('⚠ — на торги записались 2+ подтверждённых участника.')
    if by_digits and (auc or wait):
        notes.append('Аукционных номеров, по которым торги ещё не начались, здесь нет: портал не отдаёт их списком — '
                     'смотри серию.')
    notes.append('Нажми на номер — пришлю карточку с графиком.')
    out.append('\n' + ' '.join(notes))
    others = perms(key)[1:] if key.isalpha() else []
    if others:
        out.append('Те же буквы в другом порядке: %s' % ' '.join(card.scmd(region, x) for x in others))
    return '\n'.join(out)
