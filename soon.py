"""Календарь выходов: какие аукционные номера региона выйдут без аукциона в ближайшие дни.

Источник — списки торгов портала: несостоявшиеся за 8 дней и назначенные на неделю вперёд (Бишкек, 08.12.2026:
~950 и ~830 торгов, около 180 страниц списка). Чтобы применить правило отсечки, нужна история торгов номера, а она
есть только на его странице. Страницу открываем один раз: историю запоминаем (память mem, у бота — data/soon.json)
и дальше дописываем в неё торги из списков. Первый сбор по Бишкеку — 1913 страниц номеров (08.12.2026, с Мака в два
потока — 10,6 минуты; теперь по одной, дольше), следующие — только новые номера: 5 страниц и минута на списки.
"""
import datetime as dt

import card
import forecast
import series
import srs

BACK = 8            # несостоявшиеся за столько дней: после последних торгов номер выходит не позже чем через 7 дней
AHEAD = 7           # календарь на столько дней вперёд
FORGET = 150        # номер без торгов дольше этого забываем: цикл — 3 месяца плюс разрывы до 45 дней
WEEKDAY = 'пн вт ср чт пт сб вс'.split()


def _iso(d):
    return d.isoformat()


def _dt(s):
    return dt.datetime.fromisoformat(s)


def build(region, now, mem):
    """Собрать календарь региона. mem — память истории торгов {регион: …}, дополняется здесь. -> календарь."""
    since, until = now - dt.timedelta(days=BACK), now + dt.timedelta(days=AHEAD + 1)
    failed = srs.fetch_auctions(region, status=srs.AUC_FAILED, since=since)
    planned = srs.fetch_auctions(region, status=srs.AUC_PLANNED, until=until)
    reg = mem.setdefault(region, {})
    if not reg.get('upto') or _dt(reg['upto']) < since + dt.timedelta(hours=12):
        # Между сборами прошло больше окна: какие-то торги прошли мимо нас. Историю номеров читаем заново.
        reg['n'] = {}
    known = reg.setdefault('n', {})
    start, win, plan = {}, {}, {}
    for a in failed:
        win.setdefault(a['sym'], set()).add(_iso(a['at']))
        start.setdefault(a['sym'], a['start'])
    for a in planned:                       # назначенные идут от ближайших: первая строка номера — ближайшие торги
        plan.setdefault(a['sym'], a)
        start[a['sym']] = a['start']
    cand = set(win) | set(plan)
    todo = sorted(s for s in cand if s not in known)
    # Первый сбор — сотни страниц (Бишкек — 1913): по одной, чтобы не нагружать портал и чтобы карточки и слежение
    # в это время не ждали. 08.12.2026 через минуту после такого обхода в два потока (12 минут) портал лёг с HTTP 502 —
    # может быть, совпадение, но рисковать незачем.
    for sym, p in zip(todo, series._pages(region, todo, threads=1 if len(todo) > 100 else 4)):
        if p is None or not p['ok']:
            continue                        # не открылась — попробуем при следующем сборе
        if p['type'] != 'auction' or p['status'] == 'sold':
            known[sym] = {'x': p['status'], 'seen': _iso(now)}     # уже вышел без аукциона или продан — не кандидат
            continue
        known[sym] = {'f': sorted(_iso(srs.ts(a['at'])) for a in p['auctions'] if a['st'] == 'failed'),
                      'p': sorted(_iso(srs.ts(a['at'])) for a in p['auctions'] if a['st'] == 'planned')}
    for sym, dates in win.items():          # торги из списка дописываем в историю
        e = known.get(sym)
        if e and 'f' in e:
            e['f'] = sorted(set(e['f']) | dates)
    for sym, a in plan.items():
        e = known.get(sym)
        if e and 'p' in e:
            e['p'] = sorted({x for x in e['p'] if x > _iso(now)} | {_iso(a['at'])})

    today = now.date()
    items = []
    for sym in sorted(cand):
        e = known.get(sym)
        if not e or 'f' not in e:
            continue
        fc = forecast.plan([_dt(x) for x in e['f']], [_dt(x) for x in e['p'] if x > _iso(now)], now)
        if not fc or fc['off'] or not fc['rel'] or not today < fc['rel'] <= today + dt.timedelta(days=AHEAD):
            continue
        if fc['att']:
            if fc['last'] not in [d for d, real in fc['att'] if real]:
                continue                    # последние торги ещё не назначены — дата выхода только угадана
            a = plan.get(sym)
            kind, v2 = 'if', bool(a and a['at'] == fc['last'] and a['verif'] >= 2)
        else:
            kind, v2 = 'done', False
        st = start.get(sym)
        items.append({'sym': sym, 'rel': _iso(fc['rel']), 'kind': kind, 'last': _iso(fc['last']), 'start': st,
                      'np': round(st * card.DISCOUNT) if st else None, 'v2': v2})

    old = _iso(now - dt.timedelta(days=FORGET))
    for sym in [s for s, e in known.items() if max(e.get('f', []) + e.get('p', []) + [e.get('seen', '')]) < old]:
        del known[sym]
    reg['upto'] = _iso(now)
    return {'at': _iso(now), 'items': items, 'read': len(todo), 'failed': len(failed), 'planned': len(planned)}


def upcoming(cal, now):
    """Номера календаря, которые ещё не вышли: выход — в 00:00 дня rel, то есть позже сегодняшнего."""
    return [x for x in cal['items'] if dt.date.fromisoformat(x['rel']) > now.date()]


def day_name(rel, now):
    """-> ('09.12, ср', ' · эта ночь'): дата выхода и пометка, какая это ночь."""
    d = dt.date.fromisoformat(rel) if isinstance(rel, str) else rel
    tag = {1: ' · эта ночь', 2: ' · следующая ночь'}.get((d - now.date()).days, '')
    return '%s, %s' % (card.dm(d, now), WEEKDAY[d.weekday()]), tag


def _price_rows(region, items, mark=lambda x: ''):
    by = {}
    for x in items:
        by.setdefault(x['np'], []).append(x)
    out = []
    for price in sorted(by, key=lambda v: -(v or 0)):
        cmds = [card.pcmd(region, x['sym']) + mark(x) for x in sorted(by[price], key=lambda x: x['sym'])]
        out += series._rows(price, cmds)
    return out


def fmt(region, cal, now):
    """Календарь для Telegram (HTML): по дням выхода, внутри дня — сначала те, у кого торги уже закончились."""
    at = _dt(cal['at'])
    items = upcoming(cal, now)
    out = ['<b>⏳ Скоро без аукциона</b> · %s %s' % (region, srs.REGIONS.get(region, '')),
           'Календарь на %s. Цена — без аукциона (−20%% от старта), в сомах.' % card.dm(at, now, True)]
    if not items:
        out.append('\nВ ближайшие %d дней по прогнозу ничего не выходит.' % AHEAD)
    days = sorted({x['rel'] for x in items})
    for rel in days:
        today = [x for x in items if x['rel'] == rel]
        done = [x for x in today if x['kind'] == 'done']
        cond = [x for x in today if x['kind'] == 'if']
        out.append('\n📅 <b>%s, 00:00</b>%s — %d' % (day_name(rel, now) + (len(today),)))
        if done:
            out.append('торги закончились — %d:' % len(done))
            out += _price_rows(region, done)
        if cond:
            lasts = sorted({_dt(x['last']).date() for x in cond})
            out.append('если не купят на торгах %s — %d:' % (', '.join(card.dm(d, now) for d in lasts), len(cond)))
            out += _price_rows(region, cond, lambda x: ' ⚠' if x['v2'] else '')
    notes = ['\nПрогноз по правилу отсечки, ошибается примерно в 2% случаев.']
    if any(x['v2'] for x in items):
        notes.append('⚠ — на торги записались 2+ подтверждённых участника: номер, скорее всего, купят.')
    notes.append('Нажми на номер — карточка с кнопкой «Следить».')
    out.append(' '.join(notes))
    return '\n'.join(out)


def check(region, syms):
    """Открыть страницы номеров. -> {sym: страница} только для открывшихся."""
    return {s: p for s, p in zip(syms, series._pages(region, syms)) if p and p['ok']}


def tonight(region, cal, now):
    """Номера, выходящие ближайшей ночью, проверенные по их страницам: торги закончились, прогноз — на эту ночь.

    -> {sym: цена без аукциона}. Если номер купили, назначили новые торги или он уже вышел — его тут нет.
    """
    night = (now.date() + dt.timedelta(days=1)).isoformat()
    syms = [x['sym'] for x in cal['items'] if x['rel'] == night]
    out = {}
    for sym, p in check(region, syms).items():
        c = card.build(p, now)
        if (p['type'] == 'auction' and p['status'] == 'waiting' and c['rel'] and c['rel'].isoformat() == night
                and not any(x['k'] in ('fc', 'plan') for x in c['tl'])):
            out[sym] = c['np']
    return out


def evening(region, syms, cal, now):
    """Вечерняя сводка: что выходит этой ночью (syms — {sym: цена}) и сколько в следующие дни."""
    night = now.date() + dt.timedelta(days=1)
    head = '%s %s' % (region, srs.REGIONS.get(region, ''))
    if syms:
        out = ['🌙 <b>Сегодня в 00:00 без аукциона выйдут %d</b> · %s' % (len(syms), head),
               'Торги по ним закончились. Цена в сомах:']
        out += _price_rows(region, [{'sym': s, 'np': v} for s, v in syms.items()])
    else:
        out = ['🌙 <b>Этой ночью без аукциона ничего не выходит</b> · %s' % head]
    later = {}
    for x in upcoming(cal, now):
        if x['rel'] != night.isoformat():
            later[x['rel']] = later.get(x['rel'], 0) + 1
    if later:
        out.append('\nДальше: %s. Весь календарь — /soon' % ', '.join(
            '%s — %d' % (card.dm(dt.date.fromisoformat(d), now), n) for d, n in sorted(later.items())))
    if syms:
        out.append('\nВойди в кабинет портала заранее: в полночь за такими номерами охотятся. После 00:00 пришлю, '
                   'что вышло и что уже забронировали. Нажми на номер — карточка с кнопкой «Следить».')
    return '\n'.join(out)


def night_report(region, syms, now):
    """Отчёт после полуночи: что из обещанного вечером вышло. syms — номера вечерней сводки. -> текст или None."""
    got = check(region, list(syms))
    free, booked, sold, stay = [], [], [], []
    for sym in sorted(syms):
        p = got.get(sym)
        if p is None:
            continue
        if p['status'] == 'booked':
            b = p['bookings'][0] if p['bookings'] else None
            booked.append('  %s — %s' % (card.pcmd(region, sym), ('бронь %s' % srs.ts(b['at']).strftime('%H:%M')) if b else 'бронь'))
        elif p['status'] == 'sold':
            sold.append(card.pcmd(region, sym))
        elif p['type'] != 'auction' and p['status'] == 'free':
            free.append({'sym': sym, 'np': p['price2'] or p['price']})
        else:
            stay.append(card.pcmd(region, sym))
    if not (free or booked or sold or stay):
        return None
    out = ['🌅 <b>Что вышло в 00:00</b> · %s %s' % (region, srs.REGIONS.get(region, ''))]
    if free:
        out.append('\n🟢 <b>Свободны — %d</b>, сом:' % len(free))
        out += _price_rows(region, free)
    if booked:
        out.append('\n🟠 <b>Уже забронированы — %d</b>' % len(booked))
        out += booked
    if sold:
        out.append('\n🔴 <b>Проданы — %d</b>: %s' % (len(sold), ' '.join(sold)))
    if stay:
        out.append('\n⚪ <b>Не вышли — %d</b> (прогноз не сбылся или портал ещё не обновил): %s' % (len(stay), ' '.join(stay)))
    if free:
        out.append('\nБронь — в личном кабинете портала, оплата в течение 24 часов.')
    return '\n'.join(out)
