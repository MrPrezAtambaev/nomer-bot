#!/usr/bin/env python3
"""Сухой прогон сценариев бота: Telegram и портал подменены, сеть не нужна. Запуск: python3 tests/selftest.py"""
import base64
import copy
import datetime as dt
import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix='nomer-bot-test-')
os.environ['DATA_DIR'] = TMP
os.environ.setdefault('BOT_TOKEN', 'test')

import bot       # noqa: E402
import chance    # noqa: E402
import forecast  # noqa: E402
import nice      # noqa: E402
import series    # noqa: E402
import srs       # noqa: E402

REAL_FREE, REAL_AUCTIONS, REAL_ALL = srs.fetch_free, srs.fetch_auctions, srs.fetch_all_free      # дальше их подменяют
REAL_THROTTLE = srs._throttle

sent = []
last = {}       # метод Telegram -> последний payload


def fake_tg(method, payload=None, files=None, timeout=60):
    p = payload or {}
    last[method] = p
    sent.append((method, p.get('text') or p.get('caption') or ''))
    if method == 'sendWidget':
        return {'ok': False, 'description': 'Bad Request: INPUT_MEDIA_WIDGET_NOT_ALLOWED'}
    return {'ok': True, 'result': {'message_id': 9}}


bot.tg = fake_tg
bot.log = lambda *a: None
NOW = [dt.datetime(2026, 12, 13, 20, 0)]
bot.now = lambda: NOW[0]
CID = 1


def texts():
    out = [t for m, t in sent if m in ('sendMessage', 'sendPhoto', 'editMessageText')]
    sent.clear()
    return out


def auc(at, st, verif=0, total=0):
    return {'at': at, 'verif': verif, 'total': total, 'st_raw': '', 'st': st, 'id': 555 if st == 'planned' else None}


def plate(**kw):
    d = {'ok': True, 'region': '01', 'sym': '001HAI', 'digits': '001', 'letters': 'HAI', 'type': 'auction',
         'status': 'waiting', 'status_raw': '', 'price': 62000, 'price2': None, 'sold': None, 'bookings': [],
         'auctions': [auc('07.12.2026 12:00', 'failed'), auc('16.11.2026 12:15', 'failed'),
                      auc('26.10.2026 14:50', 'failed'), auc('05.10.2026 16:00', 'failed'),
                      auc('14.09.2026 15:20', 'failed')]}
    d.update(kw)
    return d


cur = [plate()]
calls = []
srs.fetch_plate = lambda region, sym, timeout=20, tries=3: (calls.append(('plate', region, sym)) or copy.deepcopy(cur[0]))
msg = lambda text: bot.on_message({'chat': {'id': CID}, 'text': text})
cb = lambda data: bot.on_callback({'id': 'q', 'message': {'chat': {'id': CID}, 'message_id': 5}, 'data': data})

# правило отсечки на четырёх реальных циклах: последние торги по правилу = фактически последние
for first, gaps in [(dt.datetime(2024, 9, 5), [14, 14, 14, 15, 14, 14, 13]), (dt.datetime(2025, 4, 28), [21] * 4),
                    (dt.datetime(2026, 2, 3), [16, 14, 14, 14, 14, 14]), (dt.datetime(2025, 9, 18), [18, 21, 21, 21, 21])]:
    ds = [first]
    for g in gaps:
        ds.append(ds[-1] + dt.timedelta(days=g))
    cut = forecast.cutoff(ds[0])
    assert next(d for d in ds if forecast.is_last(d, cut)) == ds[-1], first

# карточка: торги закончились, выход 14.12 в 00:00
msg('001 HAI')
t = texts()
assert 'выходит без аукциона' in t[-1] and '14.12' in t[-1] and '/HAI' in t[-1], t

# слежение, частота проверок, напоминания
cb('w|01|001HAI')
texts()
e = bot.S.d['watch']['01-001HAI']
assert e['hot'] == ['2026-12-14T00:00:00'], e['hot']
for when, want in [('2026-12-13 20:00', 600), ('2026-12-13 23:52', 30), ('2026-12-13 23:59:20', 2),
                   ('2026-12-14 00:00:01', 2), ('2026-12-14 00:05', 10), ('2026-12-14 00:30', 120)]:
    assert round(bot.delay_for(e, dt.datetime.fromisoformat(when))) == want, when
assert not bot.remind(e, dt.datetime(2026, 12, 13, 20, 0))
r = bot.remind(e, dt.datetime(2026, 12, 13, 21, 1))
assert len(r) == 1 and 'через 3 ч' in r[0][1], r
assert not bot.remind(e, dt.datetime(2026, 12, 13, 21, 2))
assert 'мин' in bot.remind(e, dt.datetime(2026, 12, 13, 23, 51))[0][1]

# полночь: вышел → забронирован → снова свободен → продан
NOW[0] = dt.datetime(2026, 12, 14, 0, 0, 2)
bot.check_watch('01-001HAI')
assert not texts()
cur[0] = plate(type='plain', status='free', price2=49600)
bot.check_watch('01-001HAI')
assert 'вышел без аукциона' in texts()[0]
book = {'sum': 49600, 'at': '14.12.2026 00:00', 'due': '15.12.2026 00:00', 'paid': False}
cur[0] = plate(type='plain', status='booked', price2=49600, bookings=[book])
bot.check_watch('01-001HAI')
assert 'забронирован' in texts()[0]
assert bot.S.d['watch']['01-001HAI']['hot'] == ['2026-12-15T00:00:00']
NOW[0] = dt.datetime(2026, 12, 15, 0, 0, 3)
cur[0] = plate(type='plain', status='free', price2=49600, bookings=[book])
bot.check_watch('01-001HAI')
assert 'снова свободен' in texts()[0]
cur[0] = plate(type='plain', status='sold', price2=49600, sold=49600, bookings=[dict(book, paid=True)])
bot.check_watch('01-001HAI')
assert 'продан' in texts()[0] and '01-001HAI' not in bot.S.d['watch']

# аукцион: торги не состоялись (не последние) → новые торги и 2 подтверждённых участника
NOW[0] = dt.datetime(2026, 11, 17, 19, 0)
lvs = dict(sym='777LVS', digits='777', letters='LVS')
cur[0] = plate(status='in_auction', auctions=[auc('18.11.2026 09:00', 'planned'), auc('27.10.2026 16:25', 'failed', 0, 2)], **lvs)
cb('w|01|777LVS')
assert '11.02.2027' in texts()[-1]
NOW[0] = dt.datetime(2026, 11, 18, 10, 0)
cur[0] = plate(status='waiting', auctions=[auc('18.11.2026 09:00', 'failed'), auc('27.10.2026 16:25', 'failed', 0, 2)], **lvs)
bot.check_watch('01-777LVS')
assert 'Новые назначат' in texts()[0]
NOW[0] = dt.datetime(2026, 11, 23, 10, 0)
cur[0] = plate(status='in_auction', auctions=[auc('09.12.2026 09:00', 'planned', 2, 3), auc('18.11.2026 09:00', 'failed'),
                                              auc('27.10.2026 16:25', 'failed', 0, 2)], **lvs)
bot.check_watch('01-777LVS')
t = texts()
assert len(t) == 2 and 'назначены торги' in t[0] and 'подтверждённых' in t[1], t

# маска: первый опрос молчит, новый номер — сообщение
free = [{'777ABC': 49600}]
srs.fetch_free = lambda r, d='', s='': (calls.append(('free', r, d, s)) or dict(free[0]))
msg('/sub 777')
assert 'Маска' in texts()[0]
bot.check_mask('01|777|')
assert not texts()
free[0] = {'777ABC': 49600, '777XYZ': 49600}
bot.check_mask('01|777|')
t = texts()
assert 'Свободны без аукциона' in t[0] and '/777XYZ' in t[0], t
assert bot.mask_delay(dt.datetime(2026, 11, 24, 0, 1)) == 40 and bot.mask_delay(dt.datetime(2026, 11, 23, 10, 0)) == 900

# аукционный номер со статусом «свободен» и без торгов — не свободная продажа: ни в карточке, ни в серии, ни в слежении
NOW[0] = dt.datetime(2026, 11, 18, 12, 0)
idle = dict(sym='222NAN', digits='222', letters='NAN', status='free', price=42000, auctions=[])
cur[0] = plate(**idle)
msg('222 NAN')
t = texts()[-1]
assert 'Торги не начались' in t and 'Свободен' not in t and '/NAN' in t and '/222' in t, t
cb('w|01|222NAN')
assert 'назначат торги' in texts()[-1]
cur[0] = plate(type='plain', price2=33600, **idle)
bot.check_watch('01-222NAN')
assert 'вышел без аукциона' in texts()[0]
cur[0] = plate(**idle)
bot.check_watch('01-222NAN')
t = texts()
assert len(t) == 1 and 'не назначены' in t[0] and 'свободен' not in t[0], t
cb('u|01|222NAN')
texts()
real_free, real_plate = srs.fetch_free, srs.fetch_plate
srs.fetch_free = lambda r, d='', s='', status='notSold': {'012NAN': 12000}
srs.fetch_plate = lambda region, sym, timeout=20, tries=3: (
    plate(sym=sym, status='in_auction', auctions=[auc('02.12.2026 12:55', 'planned', 2, 3)]) if sym[:3] == '001'
    else plate(**dict(idle, sym=sym, price=42000 if sym[:3] == '222' else 32000)))
text = series.fmt('01', 'NAN', series.collect('01', 'NAN', NOW[0], ['001', '222', '100']), NOW[0])
assert 'Свободны без аукциона — 1<' in text and 'торги ещё не начались — 2<' in text, text
assert text.index('/012NAN') < text.index('На аукционе — 1<') < text.index('/001NAN ⚠') < text.index('/222NAN') < text.index('/100NAN'), text

# все номера с одними цифрами: списки портала + страницы только тем, у кого торги сорвались на днях
planned = [{'sym': '777AAA', 'start': 62000, 'at': dt.datetime(2026, 11, 19, 9, 5), 'verif': 2, 'total': 3},
           {'sym': '777BBB', 'start': 50000, 'at': dt.datetime(2027, 3, 4, 10, 0), 'verif': 0, 'total': 0},
           {'sym': '777CCC', 'start': 62000, 'at': dt.datetime(2027, 3, 25, 10, 0), 'verif': 0, 'total': 0}]
failed = [dict(planned[0], sym=s, at=dt.datetime(2026, 11, 16, 12, 0)) for s in ('777AAA', '777WWW', '777ZZZ')]
srs.fetch_free = lambda r, d='', s='', status='notSold': {'777ZZZ': 49600} if status == 'notSold' else {'777KKK': 49600}
srs.fetch_auctions = lambda r, d='', s='', status=1, since=None: planned if status == srs.AUC_PLANNED else failed
calls.clear()
srs.fetch_plate = lambda region, sym, timeout=20, tries=3: (calls.append(sym) or (
    plate(sym=sym, type='plain', status='booked', price2=49600,
          bookings=[{'sum': 49600, 'at': '18.11.2026 00:01', 'due': '19.11.2026 00:01', 'paid': False}])
    if sym == '777KKK' else plate(sym=sym, auctions=[auc('16.11.2026 12:00', 'failed'), auc('26.10.2026 12:00', 'failed')])))
data = series.collect_digits('01', '777', NOW[0])
assert sorted(calls) == ['777KKK', '777WWW'], calls      # на торгах и свободные страниц не требуют
text = series.fmt('01', '777', data, NOW[0])
for part in ('<b>Цифры 777</b>', 'Свободны без аукциона — 1<', '/777ZZZ', 'На аукционе — 3<', 'Торги 19.11\n', '/777AAA ⚠',
             'Торги 04.03.2027 – 25.03.2027', 'Между торгами — 1<', '/777WWW', 'Забронированы — 1<', 'оплата до 19.11 00:01'):
    assert part in text, (part, text)
srs.fetch_free, srs.fetch_plate = real_free, real_plate

# длинный список режется на страницы: не больше 100 нажимаемых номеров в сообщении, заголовок группы повторяется
big = series.fmt('01', '123', dict(series._blank({'123%s' % (chr(65 + i // 26) + chr(65 + i % 26) + 'A'): 6750
                                                  for i in range(200)})), NOW[0])
pages = bot.paginate(big)
assert len(pages) == 3 and all(p.count('/123') <= 90 and p.startswith('<b>Цифры 123</b>') for p in pages), pages
assert pages[1].split('\n')[1].startswith('… 🟢') and sum(p.count('/123') for p in pages) == 200, pages[1]
assert [len(k) for k in bot.list_kb('01', '123', 1, 3)] == [2, 2] and [len(k) for k in bot.list_kb('01', '123', 0, 1)] == [2]

# разбор ввода и быстрый доступ через «/»
series.collect = lambda region, ser, now, digits=None, **k: (calls.append(('series', region, ser)) or {'msg': 'stub'})
series.collect_digits = lambda region, digits, now, **k: (calls.append(('digits', region, digits)) or series._blank({}))
for text, want in [('/777LVS', ('plate', '01', '777LVS')), ('/02_001ABC', ('plate', '02', '001ABC')),
                   ('01 KG 777 LVS', ('plate', '01', '777LVS')), ('/EEF', ('series', '01', 'EEF')),
                   ('/02_eeg', ('series', '02', 'EEG')), ('EEH', ('series', '01', 'EEH')), ('02 eek', ('series', '02', 'EEK')),
                   ('777', ('digits', '01', '777')), ('/070', ('digits', '01', '070')), ('/02_001', ('digits', '02', '001')),
                   ('2 555', ('digits', '02', '555')), ('03 KG 010', ('digits', '03', '010'))]:
    calls.clear()
    msg(text)
    assert calls and calls[0] == want, (text, calls)
assert 'с этими цифрами сейчас нет' in texts()[-1]
for text in ('привет мир', '01777', '7777', '77'):
    calls.clear()
    msg(text)
    assert not calls and 'Не вижу номера' in texts()[0], text

# регион по умолчанию: при первом /start спрашиваем один раз, дальше всё без региона идёт в выбранный
msg('/start')
t = texts()
assert len(t) == 2 and '01 г. Бишкек' in t[0] and 'выбери регион' in t[1], t
cb('g|02')
assert '02 г. Ош' in texts()[-1] and bot.region_of(CID) == '02'
for text, want in [('777', ('digits', '02', '777')), ('EEF', ('series', '02', 'EEF')), ('888 KYH', ('plate', '02', '888KYH')),
                   ('01 444', ('digits', '01', '444')), ('01 888 KYH', ('plate', '01', '888KYH')),
                   ('/333', ('digits', '01', '333')), ('/888KYH', ('plate', '01', '888KYH'))]:   # ссылка без региона — всегда 01
    calls.clear()
    msg(text)
    assert calls and calls[0] == want, (text, calls)
msg('/sub 555')
assert '02|555|' in bot.S.d['masks']
texts()
msg('/start')
t = texts()
assert len(t) == 1 and '02 г. Ош' in t[0], t      # второй раз не спрашиваем
msg('/region')
t = texts()[-1]
assert 'Выбери другой' in t and '02 г. Ош' in t, t
msg('/region 1')
assert '01 г. Бишкек' in texts()[-1] and bot.region_of(CID) == '01'
calls.clear()
msg('999')
assert calls[0] == ('digits', '01', '999'), calls
texts()

# листание: страница берётся из уже собранного списка и правит то же сообщение; подписка на цифры кнопкой
bot.LISTS[('01', '123')] = (0, pages)
calls.clear()
cb('p|01|123|2')
assert not calls and sent[-1][0] == 'editMessageText' and texts()[-1] == pages[2]
cb('p|01|123|99')
assert texts()[-1] == pages[2]
cb('m|01|777')
assert 'Маска' in texts()[-1] and '01|777|' in bot.S.d['masks']
assert bot.find_plates('888KYH и 111HAH') == [('01', '888KYH'), ('01', '111HAH')]
assert bot.parse_mask('02 *** HAH') == ('02', '', 'HAH') and bot.parse_mask('7777') is None
msg('/list')
assert '/777LVS' in texts()[0]

# красивые номера: оценка, подборки, кнопки
assert nice.rate('777NAN')[0] > nice.rate('777EEF')[0] > nice.rate('358EEF')[0]
assert nice.rate('001AAA')[0] > nice.rate('123AAA')[0] > nice.rate('358AAA')[0]
assert nice.rate('404NAN') == (44 + 70 + 18, 'нан, хлеб · зеркальный'), nice.rate('404NAN')
assert nice.rate('777HAH')[1] == 'НАН, хлеб · тройка' and nice.rate('358QXZ') == (0, '')
assert nice.rate('345BOS')[1] == 'босс · по порядку' and nice.rate('570WWW')[1] == 'три одинаковые · Lexus LX 570'
assert all(len(s) == 3 and s.isalpha() and s.isupper() and s.isascii() and g for s, (_, g) in nice.DICT.items())
assert not set(nice.DICT) & nice.BLOCKED and len(nice.DICT) == sum(
    len([x for x in t.replace('\n', '|').split('|') if x.strip()]) for t in nice.WORDS.values())      # без повторов
for n in range(1, 1000):
    assert 0 <= nice.digits('%03d' % n)[0] <= 100, n
pool_ = {'777NAN': 49600, '777KOT': 49600, '777QXZ': 33600, '404NAN': 12000, '505NAN': 12000, '606NAN': 12000,
         '786AZA': 6000, '316TTT': 15000, '358BMW': 1500, '358QXZ': 1500}
syms = lambda cat: [r[0] for r in nice.pick(cat, pool_)]
assert syms('top') == ['777NAN', '404NAN', '786AZA'], syms('top')     # одна серия — не больше двух, 777KOT запрещён
assert syms('cheap') == ['786AZA'] and syms('num') == ['777NAN', '777QXZ'], (syms('cheap'), syms('num'))
assert syms('mir') == ['777NAN', '404NAN', '505NAN', '606NAN'] and syms('tri') == ['316TTT'] and syms('auto') == ['358BMW']
assert syms('name') == ['786AZA'] and syms('cool') == [] and syms('kg')[0] == '777NAN'
many = {a + b + a + c * 3: 31500 for a, b, c in zip('12345678' * 3, '345678912' * 3, 'ABCDEFGHIJKLMNOPQRSTUVWX')}
assert len(many) == 24 and len(nice.pick('tri', many)) == 24 and len(nice.pick('top', many)) == nice.TRIPLES
free_ = [dict(pool_)]
srs.fetch_all_free = lambda region: (calls.append(('all', region)) or dict(free_[0]))
calls.clear()
for text, want in [('/blat', '01'), ('блатные', None), ('Красивые номера', None), ('/blat 2', '02')]:
    calls.clear()
    msg(text)
    t = texts()[-1]
    assert calls == ([('all', want)] if want else []) and 'Лучшие' in t, (text, calls, t)       # второй раз — из запаса
assert '/02_777NAN — 49 600 · нан, хлеб · тройка' in t and '02 г. Ош' in t, t
cb('b|01|mir|0')
assert sent[-1][0] == 'editMessageText' and '/404NAN' in texts()[-1]
cb('b|01|cool|7')
assert 'нет' in texts()[-1]
calls.clear()
cb('f|01|top')                                       # обновляли меньше минуты назад — портал не трогаем
assert not calls and '/777NAN' in texts()[-1]
bot.NICE['01'] = (time.time() - 100,) + bot.NICE['01'][1:]
free_[0] = {'100%s%s%s' % (a, b, a): 25600 for a in 'ABCDEFGHIJ' for b in 'KLMNOP'}
cb('b|01|num|0')
assert not calls and '/777QXZ' in texts()[-1]
cb('f|01|num')
t = texts()
assert calls == [('all', '01')] and 'читаю все' in t[0] and t[-1].count('/100') == nice.PER_PAGE, (calls, t)
cb('b|01|num|2')
assert texts()[-1].count('/100') == 60 - 2 * nice.PER_PAGE
assert [len(k) for k in bot.nice_kb('01', 'num', 1, 3)] == [2] + [2] * 6 + [1] and len(bot.nice_kb('01', 'top', 0, 1)) == 7
assert all(len(b['callback_data']) <= 64 for k in bot.nice_kb('01', 'num', 1, 3) for b in k)
for bad in ('b|01|xxx|0', 'b|10|top|0', 'b|01|top|0|0', 'f|', 'b|'):
    cb(bad)
    assert not texts(), bad
bot.NICE.clear()


def broken(region):
    raise RuntimeError('нет связи')


srs.fetch_all_free = broken
msg('/blat')
assert 'не ответил' in texts()[-1] and not bot.NICE and not bot.NICE_LOCK.locked()

# учёт входящих: кто, сколько раз, что спрашивал; /stats отвечает только владельцу
ch = bot.S.d['chats'][str(CID)]
n0, cb0 = ch['n'], ch['cb']
bot.on_message({'chat': {'id': CID}, 'from': {'first_name': 'Тест', 'username': 'tester'}, 'text': '888 <KYH>'})
cb('c|01|888KYH')
texts()
assert (ch['n'], ch['cb'], ch['name'], ch['q'][-1][1]) == (n0 + 1, cb0 + 1, '?', '888 <KYH>') and len(ch['q']) <= bot.KEEP, ch
msg('/stats')
assert 'Номера' in texts()[0]                       # чужому — обычная справка
bot.ADMIN = CID
bot.on_message({'chat': {'id': CID}, 'from': {'first_name': 'Тест', 'username': 'tester'}, 'text': '/stats'})
t = texts()[0]
assert 'Кто писал боту' in t and 'Тест @tester' in t and 'сообщений %d' % (n0 + 3) in t and '888 &lt;KYH&gt;' in t, t
# много чатов — несколько сообщений, по границе чатов, ничего не теряется (до 12.12 хвост обрезался)
saved_chats = copy.deepcopy(bot.S.d['chats'])
for i in range(40):
    bot.S.d['chats'][str(1000 + i)] = {'name': 'Чат %d' % i, 'n': 50 - i, 'cb': 1, 'last': '12.12.2026 14:00',
                                       'q': [['12.12 14:%02d' % j, '/sub %03d & <b>' % j] for j in range(20)]}
bot.on_message({'chat': {'id': CID}, 'from': {'first_name': 'Тест', 'username': 'tester'}, 'text': '/stats'})
t = texts()
assert len(t) > 1 and all(len(x) <= 3800 for x in t), [len(x) for x in t]
assert all('<code>%d</code>' % (1000 + i) in ''.join(t) for i in range(40)) and '/ban id' in t[-1], t
assert all(x.count('<b>') == x.count('</b>') and x.count('<code>') == x.count('</code>') for x in t)
bot.S.d['chats'] = saved_chats

# перенос состояния через STATE_SEED
bot.S.save(force=True)
os.remove(os.path.join(TMP, 'state.json'))
os.environ['STATE_SEED'] = base64.b64encode(json.dumps({'watch': {'01-111HAH': {'chats': [5]}}, 'offset': 7}).encode()).decode()
st = bot.Store()
assert list(st.d['watch']) == ['01-111HAH'] and st.d['offset'] == 7

# «500 сом» — цена, а не номер; «500 СОМ» и «500 COM» — номер
assert bot.find_plates('отдам за 500 сом') == [] and bot.find_plates('500сом, торг') == []
assert bot.find_plates('500 СОМ') == [('01', '500COM')] == bot.find_plates('500 COM')

# именные номера: всё после /name — имя, регион — из настройки чата; против правил — рисуем и предупреждаем
assert bot.name_text('vip  01') == 'VIP 01' and bot.name_text('lexus') == 'LEXUS' and bot.name_text('LEXUС') == 'LEXUC'
# кириллица — по звучанию, как в паспорте; у Ж, Х, Ю… второе написание — кнопкой
assert [bot.name_text(x) for x in ('Нарын', 'акыл', 'Жаныл', 'Чыңгыз', 'Өмүр 7')] == ['NARYN', 'AKYL', 'ZHANYL', 'CHYNGYZ', 'OMUR 7']
assert bot.name_variants('Жаныл', 'ZHANYL') == ['JANYL'] and bot.name_variants('Ахмед', 'AKHMED') == ['AHMED']
assert bot.name_variants('nursultan', 'NURSULTAN') == ['NURSULT', 'NRSLTN'] and bot.name_variants('01 kg', '01 KG') == ['KG 01']
assert bot.name_variants('lexus', 'LEXUS') == ['LEXUS7', 'LEXUS77'] and bot.name_variants('naryn', 'NARYN') == []
assert bot.name_text('01 kg') == '01 KG' and bot.name_text('1ABC') == '1ABC'
assert [bot.name_text(x) for x in ('☺', 'LEX-US', 'ABCDEFGHIJK', '')] == [None] * 4 and bot.name_text('ЛЕКСУС') == 'LEKSUS'
assert bot.name_breaks('NUZHDOV') == [] == bot.name_breaks('AB 12 345') == bot.name_breaks('KG')
assert len(bot.name_breaks('01 KG')) == 1 and 'больше 7' in bot.name_breaks('NUZHDOVA')[0]
texts()
msg('/name naryn')
assert last['sendPhoto']['caption'].startswith('<b>Именной номер NARYN</b> · регион 01'), last['sendPhoto']
assert last['sendPhoto']['reply_markup']['inline_keyboard'] == [[{'text': '📎 Файлом, без сжатия', 'callback_data': 'N|01|0|NARYN'}]]
cb('N|01|0|NARYN')                                    # файлом: документ PNG шире фото, Telegram его не сжимает
assert last['sendDocument']['caption'].startswith('<b>NARYN</b> · регион 01') and 'без сжатия' in last['sendDocument']['caption']
msg('/name 01 kg')                                    # «01 KG» — тоже имя: рисуем и говорим, что так не дадут
t = texts()[-1]
assert 'Именной номер 01 KG</b> · регион 01' in t and 'такой не дадут' in t and 'две латинские буквы' in t, t
msg('/name')
assert 'Напиши, какой именной номер' in texts()[-1]
msg('nuzhdov')
assert 'Именной номер NUZHDOV' in texts()[-1] and not bot.NAME_WAIT
msg('/name boss')
assert last['sendPhoto']['reply_markup']['inline_keyboard'][0][0]['callback_data'] == 'n|01|1|BOSS'
cb('n|01|1|BOSS')                                     # O как ноль: та же картинка меняется в том же сообщении
e = last['editMessageMedia']
assert e['message_id'] == 5 and 'как ноль' in e['media']['caption'] and e['reply_markup']['inline_keyboard'][0][0]['callback_data'] == 'n|01|0|BOSS'
cb('n|02|0|VIP OO')
assert 'VIP OO</b> · регион 02' in last['editMessageMedia']['media']['caption'] and 'как ноль' not in last['editMessageMedia']['media']['caption']
texts()
msg('/name lexus')                                    # проданный — предупреждаем
assert 'Уже продан: 01 KG LEXUS' in texts()[-1]
msg('/name vip 01')
assert 'Уже продан: 01 KG VIP01' in texts()[-1]
msg('/name naryn')
t = texts()[-1]
assert 'Уже продан' not in t and 'не дадут' not in t and '63-23-63' in t and len(last['sendPhoto']['caption']) < 1024, t
msg('/name Жаныл')
assert 'Именной номер ZHANYL</b> (из «Жаныл»)' in texts()[-1]
assert last['sendPhoto']['reply_markup']['inline_keyboard'][0] == [{'text': '🔁 JANYL', 'callback_data': 'v|01|JANYL'}]
cb('v|01|JANYL')                                      # вариант — новым сообщением, не правкой
assert 'Именной номер JANYL</b> · регион 01' in texts()[-1] and last['sendPhoto']['chat_id'] == CID
msg('/name lexus')
assert [b['text'] for b in last['sendPhoto']['reply_markup']['inline_keyboard'][0]] == ['🔁 LEXUS7', '🔁 LEXUS77']
msg('/name LEX-US')
assert 'только буквы, цифры' in texts()[-1]
msg('NARYN')                                          # просто слово по правилам — тоже именной
assert 'Именной номер NARYN' in texts()[-1]
msg('01kgNARYN')                                      # без /name и против правил — не угадываем
assert 'Не вижу номера' in texts()[-1]
msg('AMG')                                            # три буквы — по-прежнему серия, не именной
assert not any('Именной номер' in t for t in texts())
msg('привет')
assert 'Не вижу номера' in texts()[-1]
if bot.render.name_png('01', 'NUZHDOV'):
    assert bot.render.plate('01', '', 520, name='ABCDEFGHIJ').size == (520, 112)
    assert bot.render.plate('01', '', 520, name='OO 0', o0=True).size == (520, 112)

# перестановки букв: кнопка под серией, один список на все серии из тех же букв
assert series.perms('VVY') == ['VVY', 'VYV', 'YVV'] and len(series.perms('BQR')) == 6 and series.perms('AAA') == ['AAA']
assert [b['callback_data'] for b in bot.list_kb('01', 'EEF', 0, 1)[-1]] == ['s|01|EEF*']
assert bot.list_kb('01', 'AAA', 0, 1)[-1][0]['callback_data'] == 'm|01|AAA'          # одинаковые буквы — переставлять нечего
assert [[b['callback_data'] for b in r] for r in bot.list_kb('01', 'EEF*', 0, 1)] == [['s|01|EEF*']]
import importlib  # noqa: E402
series_real = importlib.reload(series)          # выше series.collect подменён заглушкой — берём настоящий
srs.fetch_free = lambda r, d='', s='', status='notSold': {'012%s' % s: 12000} if s == 'VYV' else {}
srs.fetch_plate = lambda region, sym, timeout=20, tries=3: (
    {'ok': False, 'msg': 'запрещено', 'region': region, 'sym': sym} if sym[3:] == 'YVV' else
    plate(sym=sym, status='in_auction', auctions=[auc('22.12.2026 12:55', 'planned')]) if sym[:3] == '001'
    else plate(sym=sym, type='plain', status='sold', price=42000))
data = series_real.collect_perms('01', 'VVY', NOW[0], ['001', '222'])
text = series_real.fmt('01', 'VVY*', data, NOW[0])
assert data['bad'] == ['YVV'] and len(data['auc']) == 2, data
for part in ('<b>Перестановки VVY</b>', 'Серии: /VVY /VYV\n', 'Свободны без аукциона — 1<', '/012VYV', 'На аукционе — 2<',
             '/001VVY /001VYV', 'Запрещённые сочетания букв: YVV'):
    assert part in text, (part, text)
text = series_real.fmt('01', 'VVY', series_real._blank({}), NOW[0])
assert text.endswith('Те же буквы в другом порядке: /VYV /YVV'), text
bot.LISTS.clear()
bot.series = series_real
calls.clear()
srs.fetch_free = lambda r, d='', s='', status='notSold': (calls.append(s) or {})
cb('s|01|VVY*')
t = texts()
assert 'Перестановки <b>VVY</b>: 3 серий' in t[0] and '<b>Перестановки VVY</b>' in t[-1] and calls == ['VVY', 'VYV'], (t, calls)
cb('p|01|VVY*|0')
assert '<b>Перестановки VVY</b>' in texts()[-1] and calls == ['VVY', 'VYV']          # листание — из памяти

# календарь выходов: торги за неделю + история номера со страницы, дальше история из памяти
NOW[0] = dt.datetime(2026, 12, 8, 20, 40)
hai = ['07.12.2026 12:00', '16.11.2026 12:15', '26.10.2026 14:50', '05.10.2026 16:00', '14.09.2026 15:20']
bbb = ['16.11.2026 11:00', '26.10.2026 11:00', '05.10.2026 11:00', '14.09.2026 11:00']
row = lambda sym, at, verif=0: {'sym': sym, 'start': 62000, 'at': srs.ts(at), 'verif': verif, 'total': verif}
F = [[row('001HAI', hai[0]), row('100CCC', '02.12.2026 10:00'), row('888DDD', '01.12.2026 10:00')]]
P = [[row('555EEE', '09.12.2026 10:00'), row('777BBB', '11.12.2026 10:00', 2)]]
srs.fetch_auctions = lambda r, d='', s='', status=1, since=None, until=None: copy.deepcopy(
    F[0] if status == srs.AUC_FAILED else P[0])
pages_ = {'001HAI': plate(auctions=[auc(x, 'failed') for x in hai]),
          '777BBB': plate(sym='777BBB', status='in_auction', auctions=[auc('11.12.2026 10:00', 'planned', 2, 3)]
                          + [auc(x, 'failed') for x in bbb]),
          '100CCC': plate(sym='100CCC', auctions=[auc('02.12.2026 10:00', 'failed')]),
          '555EEE': plate(sym='555EEE', status='in_auction', auctions=[auc('09.12.2026 10:00', 'planned')]),
          '888DDD': plate(sym='888DDD', type='plain', status='free', price2=49600)}
srs.fetch_plate = lambda region, sym, timeout=20, tries=3: (calls.append(sym) or copy.deepcopy(pages_[sym]))
calls.clear()
bot.SOON.clear()
msg('/soon')
t = texts()
assert 'первый раз' in t[0] and sorted(calls) == sorted(pages_), (t, calls)
cal = bot.SOON['01']['cal']
assert [(x['sym'], x['rel'], x['kind'], x['v2']) for x in cal['items']] == [
    ('001HAI', '2026-12-14', 'done', False), ('777BBB', '2026-12-14', 'if', True)], cal['items']
for part in ('<b>⏳ Скоро без аукциона</b> · 01', '📅 <b>14.12, пн, 00:00</b> — 2', 'торги закончились — 1:',
             '<b>49 600</b>: /001HAI', 'если не купят на торгах 11.12 — 1:', '/777BBB ⚠', '🌙 Присылать'):
    assert part in t[-1] + str(last['editMessageText']), (part, t[-1])
assert bot.SOON['01']['n']['888DDD'].get('x') == 'free'                              # вышедший — не кандидат
# назавтра: страницы открываем только новым номерам, история старых дописывается из списков
NOW[0] = dt.datetime(2026, 12, 9, 20, 40)
F[0].append(row('070NEW', '09.12.2026 10:00'))
pages_['070NEW'] = plate(sym='070NEW', auctions=[auc('09.12.2026 10:00', 'failed')])
calls.clear()
cb('K|01')
assert calls == ['070NEW'] and len(bot.SOON['01']['cal']['items']) == 2, calls
assert os.path.exists(bot.SOON_FILE) and json.load(open(bot.SOON_FILE))['01']['upto'] == '2026-12-09T20:40:00'
calls.clear()
cb('k|01|0')
assert not calls and '14.12' in texts()[-1]                                           # листание — без портала
# подписка на сводку, вечер 13.12: проверка по страницам и рассылка в 21:00; после полуночи — что вышло
cb('d|01|0')
t = texts()
assert 'в 21:00' in t[0] and '🔕 Не присылать' in str(last['editMessageText']), t
assert bot.soon_regions() == ['01']
NOW[0] = dt.datetime(2026, 12, 13, 20, 39)
jobs = []
fake_pool = type('P', (), {'submit': staticmethod(lambda fn, *a: jobs.append(a))})
bot.soon_tick(NOW[0], fake_pool)
assert not jobs
NOW[0] = dt.datetime(2026, 12, 13, 21, 0)
bot.soon_tick(NOW[0], fake_pool)
assert jobs and jobs[0][0] is bot.soon_evening, jobs
bot.SOON_JOB['busy'] = False
pages_['777BBB'] = plate(sym='777BBB', auctions=[auc('11.12.2026 10:00', 'failed')] + [auc(x, 'failed') for x in bbb])
F[0].append(row('777BBB', '11.12.2026 10:00'))           # торги 11.12 не состоялись: теперь он в списке несостоявшихся
P[0] = []
bot.soon_evening('01')
t = texts()
assert len(t) == 1 and 'выйдут 2</b>' in t[0] and '/001HAI /777BBB' in t[0] and 'o|01' in str(last['sendMessage']), t
assert bot.S.d['tonight']['01'] == {'date': '2026-12-14', 'syms': {'001HAI': 49600, '777BBB': 49600}}
jobs.clear()
bot.soon_tick(NOW[0], fake_pool)
assert not jobs                                                                       # сегодня уже разослали
NOW[0] = dt.datetime(2026, 12, 14, 0, 8)
bot.soon_tick(NOW[0], fake_pool)
assert jobs and jobs[0][0] is bot.soon_night, jobs
bot.SOON_JOB['busy'] = False
pages_['001HAI'] = plate(type='plain', status='free', price2=49600)
pages_['777BBB'] = plate(sym='777BBB', type='plain', status='booked', price2=49600,
                         bookings=[{'sum': 49600, 'at': '14.12.2026 00:01', 'due': '15.12.2026 00:01', 'paid': False}])
bot.soon_night('01')
t = texts()
assert len(t) == 1 and 'Свободны — 1' in t[0] and '/001HAI' in t[0] and '/777BBB — бронь 00:01' in t[0], t
cb('o|01')
assert sent[-1][0] == 'sendMessage' and '⏳ Скоро без аукциона' in texts()[-1]       # из сводки — новым сообщением
# «Скоро выйдут» в /blat: красивые буквы из календаря
NOW[0] = dt.datetime(2026, 12, 9, 21, 0)
bot.SOON['01']['cal']['items'].append({'sym': '777NAN', 'rel': '2026-12-12', 'kind': 'done', 'last': '', 'start': 62000,
                                       'np': 49600, 'v2': False})
cb('b|01|soon|0')
t = texts()[-1]
assert '/777NAN — 49 600 · нан, хлеб · тройка · выйдет 12.12' in t and '/001HAI' not in t, t
bot.SOON.clear()
cb('b|01|soon|0')
assert 'ещё не собран' in texts()[-1]
srs.fetch_auctions = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('nomer.srs.kg: HTTP 502'))
msg('/soon')
assert 'не ответил' in texts()[-1]


# портал лежит: человеку — с какого времени, владельцу — одно сообщение о сбое и одно, когда ожил
srs.health(True)
try:
    srs.parse_plate('<html><body>Сервис временно недоступен</body></html>', '01', '777AAA')
    raise AssertionError('страница без данных — это сбой портала')
except RuntimeError:
    pass
assert 0 <= srs.down_for() < 5 and bot.fail_text().startswith('Портал nomer.srs.kg не ответил')
srs._down['since'] -= 3600
bot.DOWN['told'] = None
bot.portal_alert()
t = texts()
assert len(t) == 1 and 'не отвечает с' in t[0] and 'не отвечает с' in bot.fail_text(), t
bot.portal_alert()
assert not texts()
assert srs.parse_plate('summary:"Туура эмес аймак"', '10', '777AAA')['ok'] is False and srs.down_for() == 0
bot.portal_alert()
assert 'снова отвечает' in texts()[0]
real_request = srs._request
srs._request = lambda *a, **k: '<html>502 Bad Gateway</html>'
try:
    srs._List('plates')
    raise AssertionError('список без формы — это сбой портала')
except RuntimeError as e:
    assert 'без формы' in str(e), e
srs._request = real_request
srs.health(True)
bot.urllib.request.urlopen = lambda *a, **k: type('R', (), {'read': staticmethod(lambda: b'<html>502</html>')})()
bot.housekeeping()                                    # шрифт номера не скачался — рисуем запасным, ничего не падает
assert not any('EuroPlate' in f for f in bot.render.PLATE_FONTS)
if bot.render.png({'title': '', 'region': '04', 'sym': '888WWW', 'place': '', 'url': '', 'tone': 'hint', 'head': 'x',
                   'sub': [], 'rows': [], 'tl': [], 'hot': [], 'warn': None}, NOW[0]):
    assert bot.render.plate('04', '888WWW', 520).size == (520, 112)

# ---------- 08.12.2026: /all, маска с потолком цены, карточка из памяти, /bron, /half ----------
NOW[0] = dt.datetime(2026, 12, 8, 15, 0)
srs.health(True)
down = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('nomer.srs.kg: HTTP 502'))


def all_plate(region, sym, timeout=20, tries=3):
    calls.append(('plate', region, sym))
    if region == '03':
        raise RuntimeError('HTTP 502')
    if region == '05':
        return {'ok': False, 'msg': 'Запрещённое сочетание', 'region': region, 'sym': sym}
    free_ = region == '02'
    return plate(region=region, sym=sym, digits=sym[:3], letters=sym[3:], type='plain', status='free' if free_ else 'sold',
                 price2=49600, sold=None if free_ else 62000, auctions=[])


srs.fetch_plate = all_plate
calls.clear()
texts()
msg('/all 777 kyh')                                   # тот же номер во всех девяти регионах
t = texts()[-1]
assert len(calls) == 9 and '777 KYH во всех регионах' in t, (calls, t)
assert '🟢 /02_777KYH г. Ош — Свободен, без аукциона · 49 600 сом' in t and '🔴 /777KYH' in t, t
assert '⚪ 03 ' in t and 'портал не ответил' in t and 'Запрещённое сочетание' in t, t
cb('a|01|777KYH')
assert '777 KYH во всех регионах' in texts()[-1]
msg('/all')
assert 'Напиши номер' in texts()[-1]
srs.fetch_plate = down
msg('/all 777KYH')
assert 'не ответил' in texts()[-1]

# карточка из памяти: портал не ответил — последняя удачная страница с пометкой, когда она прочитана
srs.fetch_plate = all_plate
bot.PAGES.clear()
msg('02 777 KYH')
assert 'Свободен' in texts()[-1]
kb = last['sendPhoto']['reply_markup']['inline_keyboard']
assert kb[-2] == [{'text': '🗺 Во всех регионах', 'callback_data': 'a|02|777KYH'},
                  {'text': '🔍 Похожие свободные', 'callback_data': 'h|02|777KYH'}], kb
# «Поделиться» — ссылка Telegram: другу текст и ссылка на бота, которая сразу открывает карточку
import urllib.parse  # noqa: E402
share = urllib.parse.parse_qs(urllib.parse.urlsplit(kb[-1][0]['url']).query)
assert kb[-1][0]['text'] == '📤 Поделиться' and kb[-1][0]['url'].startswith('https://t.me/share/url?'), kb[-1]
assert share['url'] == ['https://t.me/akyl_nomer_bot?start=02_777KYH'] and share['text'][0].startswith('02 KG 777 KYH — Свободен')
# красота — в подписи карточки
assert '✨ Красота 10/10 — КҮН, солнце · тройка' in last['sendPhoto']['caption'], last['sendPhoto']['caption']
cb('w|02|777KYH')
texts()
NOW[0] = dt.datetime(2026, 12, 8, 15, 40)
srs.fetch_plate = down
msg('02 777 KYH')
t = texts()[-1]
assert 'Портал не ответил — показываю, что было на 15:00' in t and 'Свободен' in t, t
bot.PAGES.clear()                                     # перезапуск: память пуста, но у номера под слежением страница есть
msg('02 777 KYH')
assert 'показываю, что было' in texts()[-1]
json.dumps(bot.S.d)                                   # страница в состоянии — обычный JSON
msg('02 777 KYZ')                                     # этот номер ни разу не читали
assert texts()[-1].startswith('Портал nomer.srs.kg не ответил')
srs.fetch_plate = all_plate
cb('u|02|777KYH')
texts()
NOW[0] = dt.datetime(2026, 12, 8, 15, 0)

# маска с потолком цены: новые не дороже него и подешевевшие до него; у другого чата той же маски — как раньше
assert bot.split_cap('777 до 30 000') == ('777', 30000) and bot.split_cap('777 HAH 25000') == ('777 HAH', 25000)
assert bot.split_cap('02 001') == ('02 001', None) and bot.split_cap('777 до 30к') == ('777', 30000)
assert bot.split_cap('777 30k сом') == ('777', 30000) and bot.split_cap('777') == ('777', None)
free = [{'888ABC': 49600, '888XYZ': 31000}]
srs.fetch_free = lambda r, d='', s='', status='notSold': dict(free[0])
msg('/sub 888 до 31 000')
t = texts()[-1]
assert '888 *** до 31 000 сом' in t and '/888XYZ' in t and '/888ABC' not in t, t
assert bot.S.d['masks']['01|888|']['cap'] == {'1': 31000}
bot.on_message({'chat': {'id': 2}, 'text': '/sub 888'})
texts()
free[0] = {'888ABC': 31000, '888XYZ': 31000, '888NEW': 49600, '888LOW': 25000}
bot.check_mask('01|888|')
t = texts()
assert len(t) == 2, t
assert 'до 31 000 сом' in t[0] and '/888LOW — 25 000 сом' in t[0] and '/888ABC — 31 000 сом (было 49 600)' in t[0], t[0]
assert '/888NEW' not in t[0] and '/888NEW' in t[1] and '/888LOW' in t[1] and '/888ABC' not in t[1], t[1]
msg('/list')
assert '01 · 888 *** · до 31 000 сом' in texts()[-1]
msg('/sub 888')                                       # та же маска без цены — потолок снят
assert 'не дороже' not in texts()[-1] and 'cap' not in bot.S.d['masks']['01|888|']
msg('/sub 888 до 40000')
cb('x|01|888|')
assert 'cap' not in bot.S.d['masks']['01|888|'] or '1' not in bot.S.d['masks']['01|888|']['cap']
bot.on_callback({'id': 'q', 'message': {'chat': {'id': 2}, 'message_id': 5}, 'data': 'x|01|888|'})
assert '01|888|' not in bot.S.d['masks']
texts()

# /bron: неоплаченные брони по сроку оплаты; страницы — только новым броням
booked = {'777AAA': 49600, '001NAN': 49600, '222EEE': 33600, '777BBB': 49600, '555CCC': 33600, '444OLD': 1500}
dues = {'777AAA': ('08.12.2026 16:40', '09.12.2026 16:40', False), '001NAN': ('08.12.2026 00:01', '09.12.2026 00:01', False),
        '222EEE': ('07.12.2026 22:10', '08.12.2026 22:10', False), '777BBB': ('07.12.2026 14:00', '08.12.2026 14:00', False),
        '555CCC': ('07.12.2026 10:00', '08.12.2026 10:00', True), '999ZZZ': ('08.12.2026 14:30', '09.12.2026 14:30', False),
        '444OLD': ('29.09.2026 19:54', '30.09.2026 19:54', False)}
srs.fetch_free = lambda r, d='', s='', status='notSold': dict(booked) if status == 'booked' else {}


def bron_plate(region, sym, timeout=20, tries=3):
    calls.append(sym)
    at, due, paid = dues[sym]
    return plate(region=region, sym=sym, type='plain', status='booked', price2=booked[sym], auctions=[],
                 bookings=[{'sum': booked[sym], 'at': at, 'due': due, 'paid': paid}])


srs.fetch_plate = bron_plate
calls.clear()
msg('/bron')
t = texts()
assert 'читаю сроки оплаты' in t[0] and sorted(calls) == sorted(booked), (t, calls)
t = t[-1]
order = [t.index(x) for x in ('Срок вышел', '/777BBB', 'Сегодня', '/222EEE — 33 600 сом · до 22:10', 'Завтра', '/001NAN', '/777AAA')]
assert order == sorted(order) and '/555CCC' not in t and 'Оплачено и ждёт оформления ещё 1' in t, t
assert 'Зависли' in t and '/444OLD 30.09' in t and t.index('/777AAA') < t.index('Зависли'), t
calls.clear()
msg('брони')                                          # меньше двух минут назад — из запаса
assert not calls and '/777AAA' in texts()[-1]
bot.BRON_LIST['01'] = (time.time() - 100,) + bot.BRON_LIST['01'][1:]
booked.pop('777AAA')
booked['999ZZZ'] = 62000
bot.BRON['01']['777BBB']['t'] -= 700                  # срок вышел, а бронь висит — перечитаем, но не чаще раза в 10 минут
bot.BRON['01']['444OLD']['t'] -= 700                  # зависшая с сентября — раз в 6 часов
cb('J|01')
t = texts()[-1]
assert sorted(calls) == ['777BBB', '999ZZZ'] and '/999ZZZ' in t and '/777AAA' not in t and '777AAA' not in bot.BRON['01'], calls
chance.PER_PAGE = 2
bot.BRON_LIST.clear()
calls.clear()
msg('/bron')
assert not calls and last['sendMessage']['reply_markup']['inline_keyboard'][0] == [
    {'text': 'стр. 2 из 2 ▸', 'callback_data': 'j|01|1'}], last['sendMessage']
cb('j|01|1')
assert sent[-1][0] == 'editMessageText' and '/999ZZZ' in texts()[-1]
chance.PER_PAGE = 30
srs.fetch_free = down
bot.BRON_LIST.clear()
msg('/bron 2')
assert 'не ответил' in texts()[-1]

# /half: свободные за 80% стартовой — когда подешевеют вдвое: день выхода без аукциона + 6 месяцев. Торги — пять
# несостоявшихся с шагом 21 день от первых; выход — в день отсечки (первые + 3 месяца), уценка — первые + 9 месяцев
half_free = {'777NAN': 49600, '777QXZ': 49600, '777BOS': 49600, '777KOT': 40000, '777FAR': 49600, '123ABC': 1500}
firsts = {'777NAN': dt.date(2026, 3, 15), '777QXZ': dt.date(2025, 12, 1), '777BOS': dt.date(2026, 3, 1),
          '777FAR': dt.date(2026, 8, 1), '777KOT': dt.date(2025, 9, 1)}
hist = lambda d: [auc((d + dt.timedelta(days=21 * k)).strftime('%d.%m.%Y 12:00'), 'failed') for k in range(5)]


def half_plate(region, sym, timeout=20, tries=3):
    calls.append(sym)
    start, now_ = (80000, 40000) if sym == '777KOT' else (62000, 49600)      # 40 000 — это 50% от 80 000, а не 80% от 50 000
    return plate(region=region, sym=sym, type='plain', status='free', price=start, price2=now_, auctions=hist(firsts[sym]))


assert bot.card.half_at(half_plate('01', '777NAN')) == dt.datetime(2026, 12, 15)
# как у 090AKR 08.12.2026: последние торги 11.06.2026 — последние по правилу, выход 12.06, уценка 12.12
akr = [auc(x, 'failed') for x in ('10.03.2026 10:00', '31.03.2026 10:00', '21.04.2026 10:00', '12.05.2026 10:00',
                                    '02.06.2026 10:00', '11.06.2026 13:50')]
assert bot.card.half_at(plate(price=22000, price2=17600, auctions=akr)) == dt.datetime(2026, 12, 12)
assert bot.card.half_at(plate(price=22000, price2=11000, auctions=akr)) is None          # уже 50%
calls.clear()


srs.fetch_plate = half_plate
srs.fetch_all_free = lambda region: dict(half_free)
assert sorted(chance.half_candidates(half_free, series.AUCTION_START)) == ['777BOS', '777FAR', '777KOT', '777NAN', '777QXZ']
bot.NICE.clear()
bot.HALF_NOW, bot.HALF_GAP = 3, 0
calls.clear()
msg('/half')
t = texts()
assert sorted(calls[:3]) == ['777BOS', '777FAR', '777KOT'] and 'Читаю страницы 3' in ' '.join(t), (calls, t)
for _ in range(100):                                  # остальные два дочитываются в фоне
    if not bot.HALF_JOB:
        break
    time.sleep(0.05)
assert not bot.HALF_JOB and sorted(calls) == sorted(firsts), calls
assert 'Ещё не прочитал' in t[-1] or '/777NAN' in t[-1]
cb('b|01|half|0')
t = texts()[-1]
assert 'со дня на день' in t and '/777BOS — 49 600 → <b>31 000</b>' in t and '≈ 15.12' in t and '/777NAN' in t, t
assert t.index('/777BOS') < t.index('/777NAN') and 'Ещё не прочитал' not in t, t
assert not any(x in t for x in ('/777QXZ', '/777KOT', '/777FAR', '/123ABC')), t
assert '✅ 📉 Скоро −50%' in str(last['editMessageText']['reply_markup'])
assert json.load(open(os.path.join(TMP, 'half.json')))['01']['777NAN']['half'].startswith('2026-12-15')
calls.clear()
half_free['777NAN'] = 31000                           # подешевел — из кандидатов ушёл, страницы не нужны
bot.NICE.clear()
cb('b|01|half|0')
assert not calls and '/777NAN' not in texts()[-1] and '777NAN' not in bot.HALF['01']
bot.HALF['01']['777BOS'].pop('v')                     # запись по старому правилу — перечитаем
assert chance.half_need({'777BOS': 49600}, dict(bot.HALF['01'])) == ['777BOS']
bot.NICE.clear()
srs.fetch_all_free = broken
msg('/half')
assert 'не ответил' in texts()[-1]

# прайс-лист: аукционные цифры и их стартовые цены; не прочитался — прежние
series.fetch_price_table = down
bot.refresh_prices()
assert bot.S.d['prices']['start'] == series.AUCTION_START and len(bot.S.d['prices']['auction']) == 39
series.fetch_price_table = lambda: {d: [1, 2, 3] for d in series.AUCTION_DIGITS}
bot.refresh_prices()
assert bot.S.d['prices']['start']['777'] == [1, 2, 3]
srs.fetch_plate = lambda region, sym, timeout=20, tries=3: copy.deepcopy(cur[0])

# ---------- клиент портала: списки одной сессией (поддельный портал, сеть не нужна) ----------

class FakePortal:
    """Ведёт себя как списки nomer.srs.kg: сессия по куке, все фильтры одной формой, таблица помнит свою страницу."""
    UUIDS = ['%08d-0000-0000-0000-000000000000' % i for i in range(10)]
    # свободные — как после перевыпуска портала 08.12.2026, торги — как до него: бот находит поля по подписям
    IDS = {'plates': {'form': 'j_idt49', 'status': 'j_idt55', 'disc': 'j_idt63', 'made': 'j_idt70', 'region': 'j_idt77'},
           'auctions': {'form': 'j_idt48', 'status': 'j_idt53', 'region': 'j_idt58'}}
    LABELS = {'status': 'Макамы', 'disc': 'Арзандатылган', 'made': 'Өндүрүлгөн', 'region': 'Аймагы'}

    def __init__(self):
        self.data, self.sess, self.log, self.hook = {}, {}, [], None

    def render(self, kind, rows, total):
        if kind == 'plates':
            x = ''.join('<li class="ui-datalist-item"><b class="lp-numbers">%s</b><b class="lp-letters">%s</b>'
                        '<b class="lp-pub-price">12 000</b></li>' % (r[:3], r[3:]) for r in rows)
        else:
            x = ''.join('<tr data-ri="%d"><td></td><td></td><td>01 %s %s</td><td>50 000</td><td></td><td></td><td></td>'
                        '<td></td><td>%s</td></tr>' % (i, sym[:3], sym[3:], at) for i, (sym, at) in enumerate(rows))
        return x + ('rows:%d,rowCount:%d,page:0' % (srs.ROWS[kind], total) if total is not None else '')

    def handle(self, cookie, path, data):
        kind = path.strip('/').split('.')[0]
        if data is None:
            sid = 's%d' % (len(self.log) + 1)
            self.sess[sid] = {'key': None, 'first': 0}
            self.log.append('GET')
            ids = self.IDS[kind]
            fields = ''.join('<label class="form-table-label">%s</label><br /><div id="%s"><select id="%s_input">%s</select>'
                             '</div>' % (self.LABELS[k], v, v, ''.join('<option value="%s">' % u for u in self.UUIDS)
                                         if k == 'region' else '') for k, v in ids.items() if k != 'form')
            return sid, ('<form id="j_idt20"><input name="q"/></form><form id="%s"><input name="javax.faces.ViewState" '
                         'value="vs"/>%s<input name="digits"/></form>' % (ids['form'], fields))
        st = self.sess.get(cookie)
        if st is None:
            self.log.append('expired')
            return cookie, '<partial-response><redirect url="/error/expired.xhtml"></redirect></partial-response>'
        per = srs.ROWS[kind]
        if data.get('table_pagination'):
            st['first'] = int(data['table_first'])
            self.log.append('page')
            if self.hook:
                self.hook()
            return cookie, self.render(kind, self.data.get(st['key'], [])[st['first']:st['first'] + per], None)
        ids = self.IDS[kind]
        assert data[ids['form']] == ids['form'] == data['javax.faces.partial.execute'], data      # форма — та, что на странице
        assert all(data[ids[k] + '_input'] == '' for k in ('disc', 'made') if k in ids), data
        region = '%02d' % self.UUIDS.index(data[ids['region'] + '_input'])
        st['key'] = (kind, region, data[ids['status'] + '_input'].rsplit('@', 1)[-1], data['digits'], data['series'])
        self.log.append('set')
        rows = self.data.get(st['key'], [])
        return cookie, self.render(kind, rows[st['first']:st['first'] + per], len(rows))      # страница — прежняя!


class FakeHttp:
    def __init__(self):
        self.c, self.used = True, 0.0

    def close(self):
        self.c = None

    def send(self, path, data=None, timeout=20, tries=3, jar=None, method=None):
        self.used = time.monotonic()
        if method == 'HEAD':
            PORTAL.log.append('HEAD')
            return ''
        with PORTAL_LOCK:
            sid, body = PORTAL.handle((jar or {}).get('JSESSIONID'), path, data)
        if jar is not None:
            jar['JSESSIONID'] = sid
        return body


PORTAL, PORTAL_LOCK = FakePortal(), threading.Lock()
srs._Http, srs._throttle = FakeHttp, lambda: None
for k in srs._pool:
    srs._pool[k].clear()
plates = lambda digits, n: ['%s%s' % (digits, 'A' + chr(65 + i // 26) + chr(65 + i % 26)) for i in range(n)]
PORTAL.data = {('plates', '01', 'notSold', '777', ''): plates('777', 5),
               ('plates', '02', 'notSold', '777', ''): plates('777', 70),
               ('plates', '01', 'notSold', '001', ''): plates('001', 200),
               ('plates', '01', 'notSold', '', 'BBB'): ['114BBB', '124BBB', '373BBB'],
               ('plates', '01', 'booked', '777', ''): ['777MUK'],
               ('plates', '01', 'notSold', '', ''): plates('100', 800)}


def portal(fn, *a):
    PORTAL.log.clear()
    return fn(*a), ' '.join(PORTAL.log)


r, log = portal(REAL_FREE, '01', '777')
assert sorted(r) == plates('777', 5) and log == 'GET set', (r, log)                # первая маска: открыть и выставить
r, log = portal(REAL_FREE, '01', '', 'BBB')
assert sorted(r) == ['114BBB', '124BBB', '373BBB'] and log == 'set', (r, log)      # следующая — один запрос
r, log = portal(REAL_FREE, '01', '777', '', 'booked')
assert list(r) == ['777MUK'] and log == 'set', (r, log)
r, log = portal(REAL_FREE, '02', '777')
assert len(r) == 70 and log == 'set page', (len(r), log)                           # две страницы
# ловушка портала: таблица осталась на второй странице. Короткий список пришёл бы пустым — а пустой список у маски
# значит «все номера ушли», и на следующей проверке бот разослал бы их все как новые
r, log = portal(REAL_FREE, '01', '', 'BBB')
assert sorted(r) == ['114BBB', '124BBB', '373BBB'] and log == 'set page', (r, log)
r, log = portal(REAL_FREE, '02', '777')
assert len(r) == 70 and log == 'set page', (len(r), log)
r, log = portal(REAL_FREE, '01', '001')                                            # длинный пришёл бы не с начала
assert sorted(r) == plates('001', 200) and log == 'set page page page page', (len(r), log)
r, log = portal(REAL_FREE, '01', '123', 'ZZZ')
assert r == {} and log == 'set page', (r, log)                                     # пустая маска — честно пусто
PORTAL.sess.clear()                                                                # сессия на портале истекла
r, log = portal(REAL_FREE, '01', '777')
assert sorted(r) == plates('777', 5) and log == 'expired GET set', (r, log)
try:
    REAL_FREE('01')
    raise AssertionError('слишком широкая маска должна давать ошибку')
except RuntimeError as e:
    assert 'слишком широкая' in str(e), e
r, log = portal(REAL_FREE, '01', '777')
assert sorted(r) == plates('777', 5) and log == 'set', (r, log)                    # сессия после этого жива
assert len(srs._pool['plates']) == 1, srs._pool

# весь список свободных: несколько сессий разом, ничего не теряется
row_ = lambda i: '%03d%s%s%s' % (i % 999 + 1, chr(65 + i // 676 % 26), chr(65 + i // 26 % 26), chr(65 + i % 26))
everything = [row_(i) for i in range(1030)]
PORTAL.data.update({('plates', '03', 'notSold', '', ''): everything, ('plates', '04', 'notSold', '', ''): everything[:40]})
r, log = portal(REAL_ALL, '03')
assert sorted(r) == sorted(everything) and log.count('set') == 4 and len(srs._pool['plates']) <= srs.POOL_KEEP, (len(r), log)
r, log = portal(REAL_ALL, '04')
assert sorted(r) == sorted(everything[:40]) and log.count('page') <= 1, (len(r), log)
assert portal(REAL_ALL, '05')[0] == {}


def expire():                                        # сессии истекли посреди выкачки — открываем новые и продолжаем
    if PORTAL.log.count('page') == 6:
        PORTAL.hook = None
        PORTAL.sess.clear()


PORTAL.hook = expire
r, log = portal(REAL_ALL, '03')
assert sorted(r) == sorted(everything) and 'expired' in log, (len(r), log)


def shrink():                                        # пока читали, номера раскупили: последней страницы больше нет
    PORTAL.hook = None
    PORTAL.data[('plates', '03', 'notSold', '', '')] = everything[:1020]


PORTAL.hook = shrink
r, log = portal(REAL_ALL, '03')
assert set(everything[:1020]) <= set(r) <= set(everything), len(r)
PORTAL.hook = lambda: PORTAL.data.update({('plates', '03', 'notSold', '', ''): everything[:64]})     # список рассыпался
try:
    REAL_ALL('03')
    raise AssertionError('половина списка — это ошибка, а не подборка')
except RuntimeError:
    pass
PORTAL.hook = None
# именной номер без цифр портал отдаёт в том же списке (04 OMED) — пропускаем; чужая вёрстка — по-прежнему ошибка
row = '<li class="ui-datalist-item"><a href="/plate.xhtml?symbols=%s">%s<b class="lp-letters">%s</b><b class="lp-pub-price">9</b></li>'
num = '<b class="lp-numbers">777</b>'
assert srs._plate_rows(row % ('777ABC', num, 'ABC') + row % ('nullOMED', '', 'OMED')) == {'777ABC': 9}
try:
    srs._plate_rows(row % ('777ABC', '', 'ABC'))
    raise AssertionError('непонятную строку нельзя молча пропускать')
except AttributeError:
    pass
r, log = portal(REAL_FREE, '01', '777')
assert sorted(r) == plates('777', 5), (r, log)       # после всего этого маски работают как прежде
srs._pool['plates'][1:] = []
srs._pool['http'][1:] = []

day = lambda n: (dt.datetime(2026, 11, 30) - dt.timedelta(days=n)).strftime('%d.%m.%Y 10:00')
sym = lambda c, i: '070%s%s%s' % (c, chr(65 + i // 26), chr(65 + i % 26))
PORTAL.data.update({('auctions', '01', '1', '070', ''): [(sym('P', i), day(-i)) for i in range(25)],
                    ('auctions', '01', '9', '070', ''): [(sym('F', i), day(i)) for i in range(40)],
                    ('auctions', '01', '1', '123', ''): []})
r, log = portal(REAL_AUCTIONS, '01', '070')
assert [a['sym'] for a in r] == [sym('P', i) for i in range(25)] and log == 'GET set page page', (r, log)
r, log = portal(REAL_AUCTIONS, '01', '070', '', srs.AUC_FAILED, dt.datetime(2026, 11, 18))
assert [a['sym'] for a in r] == [sym('F', i) for i in range(13)] and log == 'set page page', (r, log)   # с начала!
r, log = portal(REAL_AUCTIONS, '01', '123')
assert r == [] and log == 'set page', (r, log)
# весь регион за неделю: окно по датам, длинное — в четыре сессии вперемешку, без повторов и пропусков
hour = lambda n: (dt.datetime(2026, 12, 8, 20, 0) - dt.timedelta(hours=n)).strftime('%d.%m.%Y %H:%M')
ahead = lambda n: (dt.datetime(2026, 12, 8, 20, 0) + dt.timedelta(hours=n)).strftime('%d.%m.%Y %H:%M')
PORTAL.data.update({('auctions', '02', '9', '', ''): [('%03dFAL' % i, hour(i)) for i in range(600)],
                    ('auctions', '02', '1', '', ''): [('%03dPLN' % i, ahead(i)) for i in range(600)]})
r, log = portal(REAL_AUCTIONS, '02', '', '', srs.AUC_FAILED, dt.datetime(2026, 11, 30, 20, 0))
assert [a['sym'] for a in r] == ['%03dFAL' % i for i in range(193)] and log.count('set') == 3, (len(r), log)     # 20 страниц окна — три сессии
assert log.count('page') <= 24, log                                   # 20 страниц окна + край у каждой сессии
r, log = portal(REAL_AUCTIONS, '02', '', '', srs.AUC_PLANNED, None, dt.datetime(2026, 12, 12, 20, 0))
assert [a['sym'] for a in r] == ['%03dPLN' % i for i in range(97)], (len(r), log)
assert len(srs._pool['auctions']) == 1, srs._pool
assert len(srs._pool['http']) == 1, srs._pool        # одно соединение на всё

# соединение с порталом держим открытым, только пока человек пользуется ботом
srs._warm['until'] = 0.0
conn = srs._pool['http'][-1]
conn.used -= 100
assert not srs.warm_due()                             # никто не писал — портал не трогаем
bot.note(CID, {'first_name': 'Тест'}, '777')
assert srs.warm_due() and not srs.warm_due()          # написал, соединение простаивает — пора; второй раз не зовём
PORTAL.log.clear()
srs.warm()
assert PORTAL.log == ['HEAD'] and not srs._warm['busy'] and not srs.warm_due(), (PORTAL.log, srs._warm)
conn.used -= 100
srs._warm['until'] = 0.0
assert not srs.warm_due()                             # десять минут тишины — снова не трогаем

# Telegram: длинный опрос берёт самое давнее соединение, отправка — самое свежее; закрытое — повтор на новом
class FakeConn:
    def __init__(self, name, dead=False):
        self.name, self.sock, self.dead, self.calls = name, None, dead, []

    def request(self, m, path, body=None, headers=None):
        if self.dead:
            raise ConnectionResetError('закрыто')
        self.calls.append(path.rsplit('/', 1)[-1])

    def getresponse(self):
        return type('R', (), {'status': 200, 'read': staticmethod(lambda: b'{"ok": true}')})

    def close(self):
        self.calls.append('close')


A, B = FakeConn('A'), FakeConn('B')
bot._tg_idle[:] = [A, B]
assert bot._tg_post('getUpdates', b'{}', 'application/json', 5) == (200, b'{"ok": true}')
assert A.calls == ['getUpdates'] and [c.name for c in bot._tg_idle] == ['B', 'A'], (A.calls, bot._tg_idle)
bot._tg_post('sendMessage', b'{}', 'application/json', 5)
assert A.calls == ['getUpdates', 'sendMessage'] and B.calls == [], (A.calls, B.calls)
real_conn = bot.http.client.HTTPSConnection
bot.http.client.HTTPSConnection = lambda host, timeout=None, context=None: FakeConn('new' if context is srs.CTX else 'own ctx')
bot._tg_idle[:] = [FakeConn('old', dead=True)]
assert bot._tg_post('sendMessage', b'{}', 'application/json', 5)[0] == 200
assert [c.name for c in bot._tg_idle] == ['new'] and bot._tg_idle[0].calls == ['sendMessage'], bot._tg_idle
bot.http.client.HTTPSConnection = real_conn
bot._tg_idle[:] = []

# ---------- 12.12.2026: очередь к порталу, потолок слежения, один список на двоих ----------

# очередь: горячий номер — первым, потом человек, потом фон; внутри приоритета — по приходу
def queue(*who, age=8):
    srs.AGE, order = age, []
    srs._last[0] = time.monotonic() + 0.3       # ближайшее окно — через 0,55 с: все успеют встать в очередь

    def one(name, p):
        with srs.priority(p):
            REAL_THROTTLE()
        order.append(name)
    ts = []
    for name, p in who:
        ts.append(threading.Thread(target=one, args=(name, p)))
        ts[-1].start()
        time.sleep(0.05)
    for x in ts:
        x.join()
    srs.AGE = 8
    return order


assert queue(('фон', srs.BACK), ('человек', srs.HUMAN), ('фон2', srs.BACK), ('горячий', srs.HOT)) == \
    ['горячий', 'человек', 'фон', 'фон2']
assert queue(('фон', srs.BACK), ('человек', srs.HUMAN), age=0.2) == ['фон', 'человек']     # фон ждал дольше AGE
assert not srs._waiters
# приоритет переходит в пул потоков вместе с задачей; по умолчанию — человек
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
with srs.priority(srs.BACK), ThreadPoolExecutor(2) as ex:
    assert list(ex.map(srs.carry(lambda _: srs.prio()), [1, 2])) == [srs.BACK, srs.BACK]
assert srs.prio() == srs.HUMAN

# горячие минуты номера проверяются вперёд людей, остальное время — фоном
e = {'hot': ['2026-12-14T00:00:00']}
assert bot.watch_prio(e, dt.datetime(2026, 12, 13, 20, 0)) == srs.BACK
assert bot.watch_prio(e, dt.datetime(2026, 12, 13, 23, 52)) == srs.HOT
assert bot.watch_prio(e, dt.datetime(2026, 12, 14, 0, 5)) == srs.HOT
assert bot.watch_prio(e, dt.datetime(2026, 12, 14, 1, 0)) == srs.BACK

# потолок на всех: слежения много — обычные проверки растягиваются, горячие минуты — нет; сверх потолка не берём
saved = copy.deepcopy({k: bot.S.d[k] for k in ('watch', 'masks')})
assert bot.stretch() == 1.0
bot.S.d['masks'] = {}
bot.S.d['watch'] = {'01-%03dAAA' % i: {'region': '01', 'sym': '%03dAAA' % i, 'chats': [5], 'hot': []}
                     for i in range(900)}
assert bot.stretch() == 1.5 and bot.delay_for({'hot': []}, NOW[0]) == 900
assert bot.delay_for({'hot': ['2026-12-14T00:00:00']}, dt.datetime(2026, 12, 13, 23, 59, 30)) == 2
bot.S.d['masks'] = {'01|%03d|' % i: {'chats': [5]} for i in range(120)}
assert bot.mask_delay(dt.datetime(2026, 12, 14, 0, 1)) == 80        # 120 масок в полночь — не чаще 1,5 в секунду
assert bot.mask_delay(dt.datetime(2026, 12, 13, 10, 0)) == round(900 * (900 / 600 + 120 / 900), 6)
bot.S.d['watch'].update({'01-%03dBBB' % i: {'region': '01', 'sym': '%03dBBB' % i, 'chats': [5], 'hot': []}
                         for i in range(100)})
p = plate(sym='001HAI', status='waiting', auctions=[auc('29.11.2026 12:55', 'failed')])
c = bot.card.build(p, NOW[0])
assert 'больше портал не потянет' in bot.add_watch(CID, '01', '001HAI', p, c)
assert bot.add_watch(CID, '01', '000AAA', p, c) == '' and CID in bot.S.d['watch']['01-000AAA']['chats']    # уже есть
bot.S.d['masks'].update({'01|%03d|X' % i: {'chats': [5]} for i in range(880)})
texts()
msg('/sub 888')
assert 'больше портал не потянет' in texts()[0] and '01|888|' not in bot.S.d['masks']
bot.S.d.update(saved)

# один список на двоих: двое попросили 555 разом — портал читаем один раз, оба получают готовый
bot.LISTS.pop(('01', '555'), None)
reads, gate = [], threading.Event()


def slow(region, digits, t, on_free=None):
    reads.append(digits)
    gate.wait(2)
    return series_real._blank({'555ABC': 9000})


real_digits, bot.series.collect_digits = bot.series.collect_digits, slow
texts()
a = threading.Thread(target=bot.send_list, args=(1, '01', '555'))
b = threading.Thread(target=bot.send_list, args=(2, '01', '555'))
a.start()
time.sleep(0.1)
b.start()
time.sleep(0.1)
gate.set()
a.join()
b.join()
bot.series.collect_digits = real_digits
t = texts()
assert reads == ['555'] and sum('/555ABC' in x for x in t) == 2, (reads, t)

# блокировка: только владельцу; заблокированному — тишина, его слежение, маски и сводка сняты; /unban — вернуть
bot.ADMIN, BAD = CID, 77
bot.S.d['chats'][str(BAD)] = {'name': 'Спамер', 'soon': '01', 'n': 3}
bot.S.d['watch']['01-123ABC'] = {'region': '01', 'sym': '123ABC', 'chats': [BAD], 'hot': []}
bot.S.d['watch']['01-124ABC'] = {'region': '01', 'sym': '124ABC', 'chats': [BAD, CID], 'hot': []}
bot.S.d['masks']['01|123|'] = {'chats': [BAD], 'cap': {str(BAD): 5000}}
texts()
bot.on_message({'chat': {'id': BAD}, 'from': {'first_name': 'Спамер'}, 'text': '/unban 77'})      # не владельцу — справка
assert 'Номера' in texts()[0]
msg('/ban %d' % BAD)
t = texts()[0]
assert 'Спамер' in t and 'номеров 2, масок 1, вечерняя сводка' in t and bot.banned(BAD), t
assert '01-123ABC' not in bot.S.d['watch'] and bot.S.d['watch']['01-124ABC']['chats'] == [CID]
assert '01|123|' not in bot.S.d['masks'] and 'soon' not in bot.S.d['chats'][str(BAD)]
bot.on_message({'chat': {'id': BAD}, 'text': '777KYH'})
bot.on_callback({'id': 'q', 'message': {'chat': {'id': BAD}, 'message_id': 5}, 'data': 'c|01|888KYH'})
assert not sent and bot.S.d['chats'][str(BAD)]['n'] == 4, sent               # ни ответа, ни счёта
msg('/ban')
assert '/unban 77' in texts()[0]
msg('/stats')
assert '⛔ <b>Спамер' in texts()[0]
msg('/ban %d' % CID)
assert 'Себя' in texts()[0] and not bot.banned(CID)
msg('/unban %d' % BAD)
assert 'разблокирован' in texts()[0] and not bot.banned(BAD)
bot.on_message({'chat': {'id': BAD}, 'text': '/help'})
assert 'Номера' in texts()[0]
del bot.S.d['watch']['01-124ABC']

# ---------- 12.12.2026: похожие, подбор, свободные сразу, сводка владельцу, копия, ссылка «Поделиться» ----------
FREE = {('', 'SGL'): {'012SGL': 12000, '777SGL': 49600}, ('004', ''): {'004GUL': 8000, '004ABC': 8000, '004SGL': 8000},
        ('703', ''): {'703TIM': 9000, '703ABC': 9000}, ('', 'TIM'): {'703TIM': 9000, '111TIM': 24000}}
srs.fetch_free = lambda r, d='', s='', status='notSold': dict(FREE.get((d, s), {}))
texts()
cb('h|01|004SGL')
t = texts()[-1]
assert 'Похожие на 01 KG 004 SGL' in t and 'Те же буквы SGL</b> — 2' in t and 'Те же цифры 004</b> — 2' in t, t
assert t.index('/777SGL') < t.index('/012SGL') and '/004SGL ' not in t, t     # красивые выше, сам — нет
assert '/777SGL — 49 600 · тройка' in t and '/004GUL — 8 000 · гүл, цветок\n' in t, t     # подпись — о том, что разное

# подбор: цифры из даты, буквы из имени, сверху — где совпало всё
assert bot.pick_digits('07.03.1995')[0] == ['703', '073', '070', '995', '199']
assert bot.pick_digits('17.11.90')[0] == ['171', '711', '990', '199'] and bot.pick_digits('Айбек 777')[0] == ['777']
assert bot.pick_letters('Тимур') == ['TIM', 'TMR', 'TUR'] and bot.pick_letters('Тимур Асанов') == ['TIM', 'TMR', 'TUR', 'TAS']
assert bot.pick_letters('Жаныл') == ['ZHA', 'ZHN', 'ZYL'] and bot.pick_letters('') == []
msg('/pick')
assert 'Подберу свободные номера' in texts()[-1]
msg('/pick Тимур 7.03')
t = texts()[-1]
assert 'Подбор</b> для «Тимур 7.03» · 01' in t and 'Совпало всё</b>: /703TIM — 9 000' in t, t
assert '/703 — 2: ' in t and '\n073 — свободных нет' in t and '/TIM — 2: ' in t and '\nTMR — свободных нет' in t, t

# серия: свободные приходят первыми — сообщение показывает их, потом то же сообщение дописывается
def collect_early(region, ser, now, digits=None, on_free=None, **k):
    on_free(series_real.partial({'012' + ser: 12000}))
    return dict(series_real._blank({'012' + ser: 12000}), idle=[{'d': '777', 'start': 62000}])


real_collect, bot.series.collect = bot.series.collect, collect_early
bot.LISTS.pop(('01', 'QQQ'), None)
sent.clear()
msg('QQQ')
bot.series.collect = real_collect
edits = [p for m, p in sent if m == 'editMessageText']
assert len(edits) == 2 and '/012QQQ' in edits[0] and 'дочитываю' in edits[0] and 'торги ещё не начались' in edits[1], sent
assert 'дочитываю' not in edits[1]
texts()

# новый чат: владельцу — сразу; вечером — сводка за сутки; по воскресеньям — копия состояния файлом
bot.ADMIN = 500
bot.S.d['day'] = None
bot.on_message({'chat': {'id': 4242}, 'from': {'first_name': 'Новичок', 'username': 'nov'}, 'text': '/start'})
assert any('Новый чат</b>: Новичок @nov · <code>4242</code>' in x and 'Начал с: <code>/start</code>' in x
           for x in texts()), sent
bot.on_message({'chat': {'id': 4242}, 'text': '777KYH'})
bot.on_message({'chat': {'id': 4242}, 'text': 'EEF'})
assert not any('Новый чат' in x for x in texts())                               # второй раз — не новый
assert [bot.kind(x) for x in ('/777KYH', '02 777 kyh', '/02_EEF', 'eef', '777', '/sub 777', 'привет', '/pick@bot x')] == \
    ['номер', 'номер', 'серия', 'серия', 'цифры', '/sub', 'другое', '/pick']
d = bot.S.d['day']
assert d['msgs'] == 3 and d['new'] == {'4242': 'Новичок @nov'} and d['kinds'] == {'/start': 1, 'номер': 1, 'серия': 1}, d
bot.bump('change', 2)
bot.bump('err')
pool = ThreadPoolExecutor(1)
NOW[0] = dt.datetime(2026, 12, 13, 21, 59)                  # воскресенье, ещё рано
bot.owner_tick(NOW[0], pool)
assert 'owner_sent' not in bot.S.d
NOW[0] = dt.datetime(2026, 12, 13, 22, 0)
sent.clear()
bot.owner_tick(NOW[0], pool)
bot.owner_tick(NOW[0], pool)                                # второй раз за день — ничего
pool.shutdown(wait=True)
t = [p for m, p in sent if m == 'sendMessage']
assert len(t) == 1 and 'Сводка за сутки' in t[0] and 'Новые — 1: Новичок @nov' in t[0] and 'номер 1' in t[0], t
assert 'сообщений о переменах 2' in t[0] and 'Ошибок в боте: 1' in t[0], t[0]
assert [m for m, _ in sent].count('sendDocument') == 1 and last['sendDocument']['chat_id'] == 500
assert 'Копия состояния' in last['sendDocument']['caption'] and bot.S.d['day'] is None
sent.clear()
bot.on_message({'chat': {'id': 500}, 'text': '/backup'})
assert [m for m, _ in sent] == ['sendDocument'], sent
bot.on_message({'chat': {'id': 4242}, 'text': '/backup'})       # не владельцу — справка, без файла
assert 'sendDocument' not in [m for m, _ in sent[1:]]
texts()

# ссылка «Поделиться»: /start 01_777KYH — сразу карточка
srs.fetch_plate = all_plate
bot.on_message({'chat': {'id': 4242}, 'text': '/start 02_777KYH'})
assert last['sendPhoto']['caption'].startswith('<b>02 KG 777 KYH</b>') and not any('Номера</b> — госномера' in x for x in texts())
bot.ADMIN = CID

print('OK: все сценарии прошли')
