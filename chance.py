"""Шансы взять номер дешевле или тот, что занят: брони, которые могут сгореть (/bron), и номера, которые скоро
подешевеют вдвое (/half). Тексты для Telegram (HTML) — тоже здесь."""
import datetime as dt
import time

import card
import nice
import series
import srs

AGAIN = 600         # срок брони вышел, а номер ещё в списке — его страницу перечитываем не чаще раза в 10 минут,
AGAIN_STUCK = 6 * 3600      # а зависшие (срок вышел больше суток назад) — раз в 6 часов
STUCK = dt.timedelta(days=1)
PER_PAGE = 30       # номеров на странице
HALF_AHEAD = 60     # уценку показываем на столько дней вперёд
HALF_LATE = 14      # и столько дней после расчётной даты: портал мог снизить цену с задержкой
HALF_RULE = 2       # версия правила в памяти уценки: сменилось правило — даты пересчитываем (1 — «торги + 185 дней»)


# ---------- брони ----------

def bookings(region, cache, now, threads=2):
    """Забронированные номера региона и сроки их оплаты. Срок есть только на странице номера, поэтому страницы читаем
    только новым броням: cache — {номер: запись} между вызовами, правится на месте.
    -> (строки [{'sym', 'price', 'due', 'paid'}], сколько страниц прочитали)."""
    listed = srs.fetch_free(region, status='booked')
    for sym in list(cache):
        if sym not in listed:
            del cache[sym]
    t = time.time()

    def stale(e):
        if e['paid'] or not e['due'] or srs.ts(e['due']) >= now:
            return False
        return t - e['t'] > (AGAIN if now - srs.ts(e['due']) < STUCK else AGAIN_STUCK)

    need = [s for s in sorted(listed) if s not in cache or stale(cache[s])]
    for sym, p in zip(need, series._pages(region, need, threads)):
        if not p or not p.get('ok'):
            continue                    # не прочиталась — в списке будет без срока, прочитаем в следующий раз
        b = max(p['bookings'], key=lambda b: srs.ts(b['at'])) if p['bookings'] else None
        cache[sym] = {'t': t, 'due': b['due'] if b else None, 'paid': bool(b and b['paid'])}
    rows = []
    for sym, price in listed.items():
        e = cache.get(sym)
        rows.append({'sym': sym, 'price': price, 'due': srs.ts(e['due']) if e and e['due'] else None,
                     'paid': e['paid'] if e else None})
    return rows, len(need)


def _day(d, now):
    if d <= now:
        return '⌛ Срок вышел, бронь ещё не снята — вот-вот освободятся'
    if d.date() == now.date():
        return 'Сегодня'
    if d.date() == now.date() + dt.timedelta(days=1):
        return 'Завтра'
    return d.strftime('%d.%m')


def _note(sym):
    note = nice.rate(sym)[1]
    return ' · ' + note if note else ''


def bron_pages(region, rows, at):
    """Страницы /bron: неоплаченные брони по сроку оплаты."""
    unpaid = sorted((r for r in rows if r['paid'] is False and r['due']), key=lambda r: (r['due'], r['sym']))
    # Срок вышел больше суток назад, а бронь висит: портал её так и не снял (08.12.2026 таких в Бишкеке 9 из 43, со
    # сроками 25.06 и 30.09). Освободятся ли — неизвестно, поэтому они не в общем списке, а строкой внизу.
    stuck = [r for r in unpaid if r['due'] < at - STUCK]
    open_ = [r for r in unpaid if r['due'] >= at - STUCK]
    paid = sum(1 for r in rows if r['paid'])
    unknown = [r for r in rows if r['due'] is None and not r['paid']]
    head = ('<b>⏳ Брони</b> · %s %s\nЗабронированы, но ещё не оплачены. Не оплатят до срока — номер снова станет '
            'свободным, и его можно будет забронировать самому.' % (region, srs.REGIONS[region]))
    tail = []
    if stuck:
        tail.append('🧊 Зависли — срок оплаты вышел давно, а портал бронь так и не снял; освободятся ли, неизвестно: %s.'
                    % ', '.join('%s %s' % (card.pcmd(region, r['sym']), r['due'].strftime('%d.%m')) for r in stuck[:20]))
    if paid:
        tail.append('Оплачено и ждёт оформления ещё %d — эти уже не освободятся.' % paid)
    if unknown:
        tail.append('Срок оплаты не узнал (на странице его нет или она не открылась): %s.'
                    % ' '.join(card.pcmd(region, r['sym']) for r in unknown[:10]))
    tail.append('Нажми номер, а в карточке — «🔔 Следить»: проверю его в минуту срока и сразу напишу, если бронь '
                'сгорит. Список на %s.' % at.strftime('%H:%M'))
    tail = '\n\n' + '\n'.join(tail)
    if not open_:
        return [head + '\n\nСейчас неоплаченных броней нет.' + tail]
    out = []
    for i in range(0, len(open_), PER_PAGE):
        lines, day = [], None
        for r in open_[i:i + PER_PAGE]:
            d = _day(r['due'], at)
            if d != day:
                lines.append('\n<b>%s</b>' % d)
                day = d
            when = r['due'].strftime('%H:%M' if r['due'] > at or r['due'].date() == at.date() else '%d.%m %H:%M')
            lines.append('• %s — %s сом · до %s%s' % (card.pcmd(region, r['sym']), card.money(r['price']), when,
                                                      _note(r['sym'])))
        out.append(head + '\n' + '\n'.join(lines) + tail)
    return out


# ---------- уценка до 50% ----------

def half_candidates(free, starts):
    """Из свободных {номер: цена} — те, что продаются за 80% стартовой цены своих цифр, то есть вышли из аукциона
    и ещё не подешевели вдвое. Совпала цена и с 50% другой колонки прайса — тоже берём: рассудит страница номера."""
    out = {}
    for sym, price in free.items():
        st = starts.get(sym[:3])
        if st and price in {round(s * card.DISCOUNT) for s in st}:
            out[sym] = price
    return out


def half_need(cand, cache):
    """Каким кандидатам нужна страница: новым и тем, у кого в списке сменилась цена. Ушедших из кандидатов — убрать."""
    for sym in list(cache):
        if sym not in cand:
            del cache[sym]
    return [s for s in sorted(cand) if s not in cache or cache[s]['price'] != cand[s] or cache[s].get('v') != HALF_RULE]


def half_note(p, price):
    """Запись для памяти уценки по странице номера."""
    h = card.half_at(p) if p['status'] == 'free' and p['type'] == 'plain' else None
    return {'price': price, 'start': p['price'], 'half': h.isoformat() if h else None, 'v': HALF_RULE}


def half_items(cache, now):
    """{номер: (дата уценки, цена после неё)} — от HALF_LATE дней назад до HALF_AHEAD вперёд."""
    out = {}
    for sym, e in cache.items():
        if e.get('half') and e.get('start'):
            d = dt.datetime.fromisoformat(e['half'])
            if now - dt.timedelta(days=HALF_LATE) <= d <= now + dt.timedelta(days=HALF_AHEAD):
                out[sym] = (d, round(e['start'] * 0.5))
    return out


def half_pages(region, items, free, at, left=0):
    """Страницы /half. items — из half_items, free — нынешние цены. left — сколько страниц номеров ещё не прочитано."""
    head = ('<b>📉 Скоро −50%%</b> · %s %s\nУже продаются без аукциона за 80%% стартовой цены. Через 6 месяцев со дня '
            'выхода без аукциона цена падает до 50%% — тогда их и брать.' % (region, srs.REGIONS[region]))
    tail = ['Дата — по правилу Минцифры, день выхода — по истории торгов. Чтобы не проспать: '
            '<code>/sub 777 до 31000</code> — напишу, когда номер с этими цифрами станет не дороже этой цены.']
    if left:
        tail.append('⏳ Ещё не прочитал %d номеров — дочитываю понемногу, чтобы не нагружать портал. '
                    'Обнови через несколько минут.' % left)
    tail.append('Список на %s.' % at.strftime('%d.%m %H:%M'))
    tail = '\n\n' + '\n'.join(tail)
    rows = sorted(items, key=lambda s: (items[s][0], -nice.rate(s)[0], s))
    if not rows:
        return [head + '\n\nВ ближайшие %d дней таких нет.' % HALF_AHEAD + tail]
    out = []
    for i in range(0, len(rows), PER_PAGE):
        lines, day = [], None
        for sym in rows[i:i + PER_PAGE]:
            d, new = items[sym]
            label = 'со дня на день' if d.date() <= at.date() else '≈ ' + d.strftime('%d.%m')
            if label != day:
                lines.append('\n<b>%s</b>' % label)
                day = label
            lines.append('• %s — %s → <b>%s</b>%s' % (card.pcmd(region, sym), card.money(free.get(sym)),
                                                      card.money(new), _note(sym)))
        out.append(head + '\n' + '\n'.join(lines) + tail)
    return out
