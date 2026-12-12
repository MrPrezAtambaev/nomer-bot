#!/usr/bin/env python3
"""Телеграм-бот «Номера»: карточка госномера с nomer.srs.kg и сообщения, когда номер выходит без аукциона.

Запуск:  python3 bot.py            — бот (long polling) и слежение
         python3 bot.py card CHAT 888KYH 111HAH   — разово прислать карточки в чат
Токен — BOT_TOKEN в окружении или в файле .env рядом. Состояние — data/state.json.
"""
import collections
import ctypes
import datetime as dt
import html
import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
import zoneinfo
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import base64    # noqa: E402
import card      # noqa: E402
import chance    # noqa: E402
import nice      # noqa: E402
import render    # noqa: E402
import series    # noqa: E402
import soon      # noqa: E402
import srs       # noqa: E402

TZ = zoneinfo.ZoneInfo('Asia/Bishkek')
DATA = os.environ.get('DATA_DIR') or os.path.join(ROOT, 'data')
STATE = os.path.join(DATA, 'state.json')
DEFAULT_REGION = '01'      # пока чат не выбрал свой в /region; команды-ссылки без префикса — всегда этот регион
MAX_WATCH, MAX_MASKS = 30, 20      # на один чат
ADMIN = int(os.environ.get('ADMIN_CHAT') or 376894754)      # чат владельца: только ему отвечаем на /stats
KEEP = 20           # сколько последних запросов каждого чата помним для /stats
IDLE = 600          # обычная проверка номера, сек
MASK_IDLE = 900     # обычная проверка маски, сек
# Потолок на всех. Обычные проверки номеров и масок вместе берут у портала в среднем не больше BG_RATE запросов
# в секунду из четырёх: когда слежения больше, они растягиваются (stretch), а горячие минуты — нет. Маски с 00:00
# до 00:06 — не больше NIGHT_MASK_RATE. Новых номеров и масок сверх MAX_*_ALL не берём: дальше проверки
# растянулись бы почти втрое, а в полночь портал всё равно не успел бы. Тот же номер у другого чата — не новый.
BG_RATE, NIGHT_MASK_RATE = 1.0, 1.5
MAX_WATCH_ALL, MAX_MASKS_ALL = 1000, 1000
DOWN_ALERT = 600    # портал молчит дольше — пишем владельцу (и ещё раз, когда оживёт)
OWNER_AT = (22, 0)  # сводка владельцу за сутки; по воскресеньям (BACKUP_DAY) следом — копия state.json файлом
BACKUP_DAY = 6
BOT_USER = ['akyl_nomer_bot']       # имя бота — для ссылки «Поделиться»; при запуске берём из getMe
STARTED = ['—']                     # когда запущен — для сводки владельцу


def now():
    return dt.datetime.now(TZ).replace(tzinfo=None)


def log(*a):
    print(now().strftime('%d.%m %H:%M:%S'), *a, flush=True)


def load_env():
    path = os.path.join(ROOT, '.env')
    if os.path.exists(path):
        for line in open(path, encoding='utf-8'):
            if '=' in line and not line.lstrip().startswith('#'):
                k, v = line.strip().split('=', 1)
                os.environ.setdefault(k, v)


load_env()
TOKEN = os.environ.get('BOT_TOKEN', '')


# ---------- Telegram ----------

def _multipart(fields, files):
    b = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (b, k, v)).encode('utf-8'))
    for k, (name, data, ctype) in files.items():
        out.append(('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\nContent-Type: %s\r\n\r\n'
                    % (b, k, name, ctype)).encode('utf-8') + data + b'\r\n')
    out.append(('--%s--\r\n' % b).encode())
    return b''.join(out), 'multipart/form-data; boundary=' + b


TG_HOST = 'api.telegram.org'
# Свободные соединения с Telegram, общие на все потоки: запрос по открытому идёт 0,1 с, с новым TLS-рукопожатием —
# 0,4 с (замер с машины 19.11.2026). На каждое нажатие кнопки уходит два-три вызова.
_tg_idle, _tg_lock = [], threading.Lock()


def _tg_post(method, body, ctype, timeout):
    """POST в Bot API по открытому соединению. -> (код ответа, тело)."""
    for attempt in (0, 1):
        with _tg_lock:
            # Длинный опрос берёт самое давнее соединение и тем его освежает, отправка — самое свежее: так под ответ
            # человеку всегда лежит открытое, даже если до этого бот молчал часами.
            c = _tg_idle.pop(0 if method == 'getUpdates' else -1) if _tg_idle else None
        reused = c is not None
        try:
            if c is None:
                c = http.client.HTTPSConnection(TG_HOST, timeout=timeout, context=srs.CTX)
            elif c.sock is not None:
                c.sock.settimeout(timeout)
            c.request('POST', '/bot%s/%s' % (TOKEN, method), body=body, headers={'Content-Type': ctype})
            r = c.getresponse()
            data = r.read()
        except Exception as e:
            if c is not None:
                c.close()
            # Telegram закрыл простаивавшее соединение: запрос до него не дошёл, повторяем на новом. Таймаут — другое
            # дело: запрос мог быть выполнен, его повторяет только tg() со своей паузой.
            stale = isinstance(e, (OSError, http.client.BadStatusLine, http.client.CannotSendRequest))
            if reused and attempt == 0 and stale and not isinstance(e, (TimeoutError, socket.timeout)):
                continue
            raise
        with _tg_lock:
            keep = len(_tg_idle) < 4
            if keep:
                _tg_idle.append(c)
        if not keep:
            c.close()
        return r.status, data


def tg(method, payload=None, files=None, timeout=60):
    payload = payload or {}
    for attempt in range(3):
        try:
            if files:
                fields = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
                          for k, v in payload.items()}
                body, ctype = _multipart(fields, files)
            else:
                body, ctype = json.dumps(payload, ensure_ascii=False).encode('utf-8'), 'application/json'
            status, data = _tg_post(method, body, ctype, timeout)
            if status == 200:
                return json.loads(data)
            try:
                r = json.loads(data)
            except Exception:
                r = {'ok': False, 'description': 'HTTP %s' % status}
            wait = (r.get('parameters') or {}).get('retry_after')
            if wait and attempt < 2:
                time.sleep(min(wait, 30) + 0.5)
                continue
            return r
        except Exception as e:      # сеть
            if attempt == 2:
                return {'ok': False, 'description': 'сеть: %s' % e}
            time.sleep(1 + attempt)
    return {'ok': False, 'description': 'не отправлено'}


def say(chat, text, kb=None, silent=False):
    p = {'chat_id': chat, 'text': text, 'parse_mode': 'HTML', 'disable_web_page_preview': True}
    if kb:
        p['reply_markup'] = {'inline_keyboard': kb}
    if silent:
        p['disable_notification'] = True
    r = tg('sendMessage', p)
    if not r.get('ok'):
        log('sendMessage', chat, r.get('description'))
    return r


# ---------- портал не отвечает ----------

def down_since():
    """С какого времени портал не отвечает, строкой; None — отвечает или замолчал меньше 5 минут назад."""
    d = srs.down_info()
    if not d or time.time() - d[0] < 300:
        return None
    t = dt.datetime.fromtimestamp(d[0], TZ).replace(tzinfo=None)
    return t.strftime('%H:%M' if t.date() == now().date() else '%d.%m %H:%M')


def fail_text():
    """Что сказать человеку, когда портал не ответил."""
    since = down_since()
    if since:
        return ('Портал nomer.srs.kg не отвечает с %s — сбой на их стороне. Слежение и маски проверят сами, '
                'как только он оживёт.' % since)
    return 'Портал nomer.srs.kg не ответил, попробуй ещё раз через минуту.'


def quiet():
    """Портал лежит дольше 5 минут: о сбое уже знаем, каждую неудачную проверку в лог не пишем."""
    return srs.down_for() > 300


# ---------- состояние ----------

class Store:
    def __init__(self):
        self.lock = threading.RLock()
        self.dirty = False
        self.d = {'chats': {}, 'watch': {}, 'masks': {}, 'offset': 0}
        seed = os.environ.get('STATE_SEED')
        if seed and not os.path.exists(STATE):      # переезд: первый запуск на пустом томе
            try:
                os.makedirs(DATA, exist_ok=True)
                with open(STATE, 'wb') as f:
                    f.write(base64.b64decode(seed))
                log('state.json создан из STATE_SEED')
            except Exception as e:
                log('STATE_SEED не применён:', e)
        if os.path.exists(STATE):
            try:
                self.d.update(json.load(open(STATE, encoding='utf-8')))
            except Exception as e:
                log('state.json не прочитан:', e)

    def save(self, force=False):
        with self.lock:
            if not (self.dirty or force):
                return
            os.makedirs(DATA, exist_ok=True)
            tmp = STATE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.d, f, ensure_ascii=False)
            os.replace(tmp, STATE)
            self.dirty = False

    def chat(self, cid):
        with self.lock:
            return self.d['chats'].setdefault(str(cid), {'mode': 'widget'})

    def touch(self):
        self.dirty = True


S = Store()


def wkey(region, sym):
    return '%s-%s' % (region, sym)


# ---------- учёт входящих ----------

def who(u):
    name = ' '.join(x for x in (u.get('first_name'), u.get('last_name')) if x)
    return (name + (' @' + u['username'] if u.get('username') else '')).strip() or '?'


def note(cid, user, text=None, button=None):
    """Кто пишет боту, сколько раз и что спрашивал: счёт и последние запросы — в состоянии, вся история — в логе."""
    srs.touch()
    with S.lock:
        S.d.setdefault('since', now().strftime('%d.%m.%Y %H:%M'))
        new = str(cid) not in S.d['chats']
        ch = S.chat(cid)
        ch['name'], ch['last'] = who(user), now().strftime('%d.%m.%Y %H:%M')
        if text is None:
            ch['cb'] = ch.get('cb', 0) + 1
        else:
            ch['n'] = ch.get('n', 0) + 1
            ch['q'] = (ch.get('q') or [])[1 - KEEP:] + [[ch['last'][:5] + ch['last'][10:], text[:60]]]
        S.touch()
        name = ch['name']
        day = day_stats()
        day['chats'][str(cid)] = name
        if text is None:
            day['btn'] += 1
        else:
            day['msgs'] += 1
            k = kind(text)
            day['kinds'][k] = day['kinds'].get(k, 0) + 1
        if new:
            day['new'][str(cid)] = name
    log('IN', cid, name, '|', ' '.join(text.split())[:200] if text is not None else 'кнопка %s' % button)
    if new and cid != ADMIN:
        say(ADMIN, '👋 <b>Новый чат</b>: %s · <code>%s</code>\nНачал с: <code>%s</code>'
            % (html.escape(name), cid, html.escape(' '.join((text or 'кнопки %s' % button).split())[:100])))


# То, что люди присылают, — по видам: для сводки владельцу. Команды — как есть, остальное — номер, серия, цифры.
CMDS = ('/start', '/help', '/list', '/sub', '/mode', '/region', '/blat', '/soon', '/name', '/bron', '/half', '/all',
        '/pick')


def kind(text):
    first = (text.split() or [''])[0].split('@')[0].lower()
    if first in CMDS or first in ('/stats', '/ban', '/unban', '/backup'):
        return first
    q = re.sub(r'^0?[1-9][\s_\-]+', '', norm(text[1:] if first.startswith('/') else text).strip())
    if PLATE.search(q):
        return 'номер'
    if re.fullmatch(r'(?:KG\s*)?[A-Z]{3}\*?', q):
        return 'серия'
    if re.fullmatch(r'\d{3}', q):
        return 'цифры'
    return 'другое'


def day_stats():
    """Счётчики с прошлой сводки владельцу. Зовётся под S.lock."""
    d = S.d.get('day')
    if not d:
        d = S.d['day'] = {'from': now().strftime('%d.%m %H:%M'), 'msgs': 0, 'btn': 0, 'chats': {}, 'new': {},
                          'kinds': {}, 'change': 0, 'mask': 0, 'down': 0, 'err': 0}
    return d


def bump(k, n=1):
    with S.lock:
        d = day_stats()
        d[k] = d.get(k, 0) + n
        S.touch()


STATS_MAX = 60      # столько чатов показывает /stats — самые разговорчивые; это 5–6 сообщений


def cmd_stats(cid):
    """Кто писал боту. Длинный отчёт — несколькими сообщениями, по границе чатов: резать текст посередине нельзя —
    до 12.12.2026 он обрезался на 3900–4000 знаках, и последние чаты пропадали, а разрезанный тег сломал бы всё."""
    with S.lock:
        chats = sorted(S.d['chats'].items(), key=lambda kv: -kv[1].get('n', 0))
        since = S.d.get('since')
    e = html.escape
    blocks = ['<b>Кто писал боту</b> — чатов %d, счёт с %s' % (len(chats), since or '—')]
    for k, ch in chats[:STATS_MAX]:
        lines = ['• %s<b>%s</b> · <code>%s</code> · регион %s' % ('⛔ ' if banned(k) else '',
                                                                e(ch.get('name') or 'имя ещё не видел'), k,
                                                                ch.get('region') or DEFAULT_REGION)]
        if not ch.get('n') and not ch.get('cb'):
            lines.append('  с начала счёта не писал')
        else:
            lines.append('  сообщений %d, нажатий кнопок %d, последний раз %s'
                         % (ch.get('n', 0), ch.get('cb', 0), ch.get('last')))
            if ch.get('q'):
                lines.append('  ' + ' · '.join('%s <code>%s</code>' % (t, e(q)) for t, q in ch['q'][-10:]))
        blocks.append('\n'.join(lines))
    if len(chats) > STATS_MAX:
        blocks.append('… и ещё %d' % (len(chats) - STATS_MAX))
    blocks.append('Заблокировать: <code>/ban id</code>, список и разблокировать — /ban')
    msgs = ['']
    for b in blocks:
        if msgs[-1] and len(msgs[-1]) + 2 + len(b) > 3800:
            msgs.append('')
        msgs[-1] += ('\n\n' if msgs[-1] else '') + b
    for text in msgs:
        say(cid, text)


# ---------- владельцу: сводка за сутки и копия состояния ----------

def owner_digest():
    """Сводка за сутки владельцу (в OWNER_AT): кто писал, что спрашивал, слежение, сбои. Счётчики — с прошлой сводки."""
    with S.lock:
        d = dict(day_stats())
        S.d['day'] = None
        S.touch()
        nw, nm, total = len(S.d['watch']), len(S.d['masks']), len(S.d['chats'])
        wc = len({c for x in S.d['watch'].values() for c in x['chats']})
        mc = len({c for x in S.d['masks'].values() for c in x['chats']})
    e = html.escape

    def names(m):
        v = list(m.values())
        return ', '.join(e(x) for x in v[:12]) + (' и ещё %d' % (len(v) - 12) if len(v) > 12 else '')
    kinds = sorted(d['kinds'].items(), key=lambda kv: -kv[1])
    lines = ['📊 <b>Сводка за сутки</b> · с %s' % d['from']]
    lines.append('Писали %d из %d чатов: %s' % (len(d['chats']), total, names(d['chats'])) if d['chats'] else
                 'Никто не писал.')
    if d['new']:
        lines.append('🆕 Новые — %d: %s' % (len(d['new']), names(d['new'])))
    lines.append('Сообщений %d, нажатий кнопок %d%s' % (d['msgs'], d['btn'], ' · ' + ', '.join(
        '%s %d' % (k, v) for k, v in kinds[:8]) if kinds else ''))
    lines.append('Слежение: %d номеров у %d чатов, %d масок у %d · сообщений о переменах %d, по маскам %d'
                 % (nw, wc, nm, mc, d['change'], d['mask']))
    since = down_since()
    lines.append('Портал: %s%s' % ('не отвечал %d мин' % d['down'] if d['down'] else 'без сбоев',
                                   ' · сейчас не отвечает с %s' % since if since else ''))
    mb = rss_mb()
    lines.append('Ошибок в боте: %d%s · работает с %s' % (d['err'], ' · память %d МБ' % mb if mb else '', STARTED[0]))
    lines.append('Подробно — /stats')
    say(ADMIN, '\n'.join(lines))


def send_backup(cid):
    """state.json файлом: подписки, маски, чаты. Диск машины умрёт — из этого файла бот поднимется как был."""
    S.save(force=True)
    with S.lock:
        with open(STATE, 'rb') as f:
            raw = f.read()
        n = (len(S.d['chats']), len(S.d['watch']), len(S.d['masks']))
    t = now()
    cap = ('💾 <b>Копия состояния бота</b> на %s: чатов %d, номеров под слежением %d, масок %d.\n'
           'Восстановить: остановить бота, положить файл в <code>/opt/nomer-bot/data/state.json</code> (владелец '
           'nomerbot, права 600), запустить.' % ((t.strftime('%d.%m %H:%M'),) + n))
    r = tg('sendDocument', {'chat_id': cid, 'caption': cap, 'parse_mode': 'HTML'},
           files={'document': ('state-%s.json' % t.strftime('%Y-%m-%d'), raw, 'application/json')})
    log('BACKUP', '%d КБ' % (len(raw) // 1024), 'ok' if r.get('ok') else r.get('description'))


def owner_tick(t, pool):
    """Раз в секунду из цикла слежения: в OWNER_AT — сводка владельцу, по воскресеньям следом копия состояния."""
    today = t.date().isoformat()
    if (t.hour, t.minute) < OWNER_AT or S.d.get('owner_sent') == today:
        return
    with S.lock:
        S.d['owner_sent'] = today
        S.touch()
    pool.submit(srs.carry(owner_job), t.weekday() == BACKUP_DAY)


def owner_job(backup):
    try:
        owner_digest()
        if backup:
            send_backup(ADMIN)
    except Exception:
        log('owner', traceback.format_exc())


# ---------- блокировка чатов (/ban, /unban — только владельцу) ----------

def banned(cid):
    return str(cid) in (S.d.get('banned') or {})


def cmd_ban(cid, arg, on=True):
    """/ban id — бот молча пропускает всё от этого чата и снимает его слежение, маски и вечернюю сводку.
    Писать боту ему Telegram не запретит: сообщения дойдут, но ответа не будет. /unban id — вернуть.
    /ban без id — кто заблокирован."""
    m = re.fullmatch(r'-?\d+', arg.strip())
    with S.lock:
        bans = S.d.setdefault('banned', {})
        if not m:
            if not bans:
                return say(cid, 'Заблокированных нет. Заблокировать: <code>/ban id</code> — id чата есть в /stats.')
            return say(cid, '<b>Заблокированы</b>\n' + '\n'.join(
                '• <b>%s</b> · <code>%s</code> · с %s — <code>/unban %s</code>'
                % (html.escape(b.get('name') or '?'), k, b.get('at'), k) for k, b in bans.items()))
        k = str(int(m.group()))
        name = (S.d['chats'].get(k) or {}).get('name') or 'чат %s' % k
        if not on:
            if bans.pop(k, None) is None:
                return say(cid, '%s и так не заблокирован.' % html.escape(name))
            S.touch()
            log('UNBAN', k, name)
            return say(cid, '✅ <b>%s</b> разблокирован: бот снова ему отвечает. Слежение и маски не вернулись — '
                            'он их заведёт сам.' % html.escape(name))
        if int(k) == ADMIN:
            return say(cid, 'Себя заблокировать нельзя.')
        if k in bans:
            return say(cid, '%s уже заблокирован.' % html.escape(name))
        watch = masks = 0
        for store in (S.d['watch'], S.d['masks']):
            for key, e in list(store.items()):
                if int(k) in e['chats']:
                    e['chats'].remove(int(k))
                    (e.get('cap') or {}).pop(k, None)
                    if store is S.d['watch']:
                        watch += 1
                    else:
                        masks += 1
                    if not e['chats']:
                        del store[key]
        eve = (S.d['chats'].get(k) or {}).pop('soon', None)
        bans[k] = {'name': name, 'at': now().strftime('%d.%m.%Y %H:%M')}
        S.touch()
    NAME_WAIT.pop(int(k), None)
    log('BAN', k, name, 'номеров %d, масок %d' % (watch, masks))
    say(cid, '⛔ <b>%s</b> заблокирован: на его сообщения и кнопки бот не отвечает. Снято со слежения: номеров %d, '
             'масок %d%s. Писать боту он сможет — Telegram этого не запрещает, но ответа не получит.\n'
             'Вернуть: <code>/unban %s</code>' % (html.escape(name), watch, masks,
                                                 ', вечерняя сводка' if eve else '', k))


def watching(cid, region, sym):
    e = S.d['watch'].get(wkey(region, sym))
    return bool(e and cid in e['chats'])


# ---------- разбор ввода ----------

CYR = str.maketrans('АВЕКМНОРСТУХ', 'ABEKMHOPCTYX')
MONEY = re.compile(r'(?<=\d)(\s*)сом(?![а-яёa-z])')     # «500 сом» — это цена, а не номер 500 COM; «500 СОМ» — номер
PLATE = re.compile(r'(?<![0-9A-Z])(?:(0?[1-9])[\s\-]*(?:KG)?[\s\-]*)?(\d{3})[\s\-]*([A-Z]{3})(?![0-9A-Z])')


def norm(text):
    return (text or '').upper().translate(CYR)


NAME_CHARS = re.compile(r'[A-Z0-9]+(?: [A-Z0-9]+)*')     # что можно нарисовать: латиница, цифры, одиночные пробелы
NAME_MAX = 7        # постановление Кабмина №760 (2025): от 2 до 7 символов; пробел не считаем (продавали VIP 01, DXB F3)
NAME_DRAW = 10      # длиннее на знаке крупно не нарисовать
NAME_WAIT = {}      # чат -> когда спросили текст именного номера (после /name без текста)


# Проданные именные номера — разовое сообщение ГРС 26.08.2020 (vb.kg): 24 номера за 2016–2020. Это не реестр, новее нет:
# база выданных — только в Госцентре регистрации ТС, онлайн её не видно (проверено 08.12.2026, CLAUDE.md).
SOLD_NAMES = {n.replace(' ', ''): (r, n) for r, n in [
    ('04', 'LX1AAA'), ('01', 'AMG'), ('01', 'LEXUS'), ('01', 'VIP01'), ('01', 'RJS'), ('01', 'DXB F3'), ('01', 'NOK01'),
    ('01', 'NOK02'), ('01', 'NOK03'), ('01', 'NUZHDOV'), ('01', 'CRUISER'), ('01', 'KING'), ('07', 'MM007M'),
    ('01', 'KUSH001'), ('01', 'APO'), ('01', 'ZZ77777'), ('01', 'BB7777'), ('01', 'AMG001'), ('01', 'TIMUR F'),
    ('01', 'LEV888'), ('01', 'QUANTUM'), ('01', 'SI 2401'), ('01', 'ZZZ7777'), ('01', 'LIKA')]}
SOLD_AT = '26.08.2020'
CENTER = 'Госцентр регистрации ТС, Бишкек: (0312) 63-23-63, ул. Валиханова, 2'


# Кириллица -> латиница, как в паспорте: Нарын -> NARYN, Жаныл -> ZHANYL. У части букв есть второе написание — его бот
# предлагает кнопкой (Ж — ZH или J, Х — KH или H).
TRANSLIT = dict(zip('АБВГДЕЁЖЗИЙКЛМНҢОӨПРСТУҮФХЦЧШЩЪЫЬЭЮЯ', [
    'A', 'B', 'V', 'G', 'D', 'E', 'YO', 'ZH', 'Z', 'I', 'Y', 'K', 'L', 'M', 'N', 'NG', 'O', 'O', 'P', 'R', 'S', 'T', 'U',
    'U', 'F', 'KH', 'TS', 'CH', 'SH', 'SCH', '', 'Y', '', 'E', 'YU', 'YA']))
TRANSLIT_ALT = {'Ж': 'J', 'Х': 'H', 'Ц': 'C', 'Й': 'I', 'Ю': 'IU', 'Я': 'IA', 'Ң': 'N', 'Ё': 'E', 'Щ': 'SHCH'}
CYR_ANY, LAT_ANY = re.compile('[А-ЯЁҢӨҮ]'), re.compile('[A-Z]')


def translit(raw, alt=()):
    """Имя кириллицей -> латиницей. alt — буквы, которые писать вторым способом. Латиница с парой кириллических букв
    (LEXUС) — опечатка раскладки: такие буквы меняем на похожие по виду, как в номерах."""
    t = (raw or '').upper()
    if not CYR_ANY.search(t):
        return t
    if LAT_ANY.search(t):
        return norm(t)
    t = re.sub('Ң(?=[ГК])', 'Н', t)        # Чыңгыз -> CHYNGYZ: перед Г и К пишут просто N
    return ''.join((TRANSLIT_ALT[ch] if ch in alt else TRANSLIT[ch]) if ch in TRANSLIT else ch for ch in t)


def name_text(raw):
    """Текст именного номера из ввода (VIP 01, lexus, 01 kg, Нарын). -> строка или None, если такое не нарисовать.
    Против правил (01 KG, 8 знаков) — рисуем, а что не так, говорит name_breaks."""
    t = ' '.join(translit(raw).split())
    return t if NAME_CHARS.fullmatch(t) and len(t.replace(' ', '')) <= NAME_DRAW else None


def name_breaks(name):
    """Что в имени против правил (приложение 9 к постановлению №760). -> список, пустой — всё по правилам."""
    out = []
    if not re.match(r'[A-Z]{2}', name):
        out.append('в начале должны быть две латинские буквы')
    n = len(name.replace(' ', ''))
    if n > NAME_MAX:
        out.append('больше %d символов (здесь %d)' % (NAME_MAX, n))
    return out


def name_variants(raw, name):
    """Другие варианты имени — кнопками, только по правилам: второе написание кириллических букв (Ж — ZH или J); против
    правил — как поправить (длинное сократить, цифры из начала перенести в конец); проданное — с цифрами в конце."""
    out = []
    t = (raw or '').upper()
    if CYR_ANY.search(t) and not LAT_ANY.search(t):
        amb = [ch for ch in TRANSLIT_ALT if ch in t]
        out += [translit(raw, (ch,)) for ch in amb] + ([translit(raw, amb)] if len(amb) > 1 else [])
    base = name.replace(' ', '')
    if len(base) > NAME_MAX:
        out += [base[:NAME_MAX], base[0] + re.sub('[AEIOUY]', '', base[1:])]
    m = re.fullmatch(r'([0-9 ]+)([A-Z].*)', name)
    if m:
        out.append('%s %s' % (m.group(2).strip(), m.group(1).strip()))
    if base in SOLD_NAMES:
        out += [base + d for d in ('7', '77', '777')]
    res = []
    for v in out:
        v = name_text(v)
        if v and v != name and v not in res and not name_breaks(v):
            res.append(v)
    return res[:4]


def find_plates(text, region=DEFAULT_REGION):
    out = []
    for m in PLATE.finditer(norm(MONEY.sub(r'\1   ', text or ''))):
        item = ((m.group(1) or region).zfill(2), m.group(2) + m.group(3))
        if item not in out:
            out.append(item)
    return out[:5]


def parse_mask(text, region=DEFAULT_REGION):
    """«777», «01 777», «HAH», «02 *** HAH», «777 HAH» -> (регион, цифры, буквы) или None."""
    toks = [t for t in re.split(r'[\s,;]+', norm(text)) if t and set(t) != {'*'}]
    digits, series = '', ''
    if len(toks) > 1 and re.fullmatch(r'0?[1-9]', toks[0]):
        region = toks.pop(0).zfill(2)
    for t in toks:
        t = t.replace('KG', '') if t != 'KG' else ''
        m = re.fullmatch(r'(\d{3})?([A-Z]{3})?', t)
        if not t:
            continue
        if not m or not (m.group(1) or m.group(2)):
            return None
        digits = m.group(1) or digits
        series = m.group(2) or series
    return (region, digits, series) if digits or series else None


def mask_title(region, digits, series):
    return '%s · %s %s' % (region, digits or '***', series or '***')


# ---------- карточка ----------

def keyboard(c, cid):
    region, sym = c['region'], c['sym']
    rows = []
    if c['state'] not in ('sold', 'unknown'):
        w = watching(cid, region, sym)
        rows.append([{'text': '🔕 Не следить' if w else '🔔 Следить', 'callback_data': '%s|%s|%s' % ('u' if w else 'w', region, sym)},
                     {'text': '🔄 Обновить', 'callback_data': 'r|%s|%s' % (region, sym)}])
    row = [{'text': '🌐 Страница номера', 'url': c['url']}]
    if c['auction_id']:
        row.append({'text': '🔨 Торги', 'url': '%s/auction.xhtml?id=%d' % (srs.BASE, c['auction_id'])})
    rows.append(row)
    rows.append([{'text': '🗺 Во всех регионах', 'callback_data': 'a|%s|%s' % (region, sym)},
                 {'text': '🔍 Похожие свободные', 'callback_data': 'h|%s|%s' % (region, sym)}])
    rows.append([{'text': '📤 Поделиться', 'url': share_url(c)}])
    return rows


def share_url(c):
    """Ссылка «Поделиться»: Telegram предложит выбрать чат, другу придёт текст и ссылка на бота, которая сразу
    открывает карточку (t.me/бот?start=01_777KYH). Инлайн-режим для этого не нужен."""
    link = 'https://t.me/%s?start=%s_%s' % (BOT_USER[0], c['region'], c['sym'])
    text = '%s — %s' % (c['title'], c['head'])
    return 'https://t.me/share/url?' + urllib.parse.urlencode({'url': link, 'text': text})


PLATE_FONT_URL = srs.BASE + '/javax.faces.resource/EuroPlate.ttf.xhtml?ln=fonts'


def plate_font():
    """Шрифт номерного знака «Euro Plate» — тот, которым рисует портал. Кладём в data/ с самого портала: в репозиторий
    его не кладём — он чужой (© Andy Hoppe, All Rights Reserved). Не скачался — номер рисуется запасным шрифтом."""
    path = os.path.join(DATA, 'EuroPlate.ttf')
    if path in render.PLATE_FONTS:
        return
    if not os.path.exists(path):
        try:
            req = urllib.request.Request(PLATE_FONT_URL, headers={'User-Agent': srs.UA})
            data = urllib.request.urlopen(req, timeout=20, context=srs.CTX).read()
            if data[:4] != b'\x00\x01\x00\x00' or len(data) < 4000:
                raise ValueError('пришёл не шрифт, %d байт' % len(data))
            os.makedirs(DATA, exist_ok=True)
            with open(path + '.tmp', 'wb') as f:
                f.write(data)
            os.replace(path + '.tmp', path)
            log('шрифт номера скачан с портала')
        except Exception as e:
            log('шрифт номера не скачан:', e)
            return
    render.PLATE_FONTS.insert(0, path)


WIDGET_OFF = [0.0]      # до какого времени не пробовать виджеты: Telegram пока пускает к ним не всех ботов


PAGES = collections.OrderedDict()   # (регион, номер) -> (когда по Бишкеку, страница): последние удачные — на случай сбоя
PAGES_MAX = 300
PAGES_LOCK = threading.Lock()


def remember(p):
    """Запомнить удачно прочитанную страницу номера: портал ляжет — покажем карточку из неё."""
    with PAGES_LOCK:
        k = (p['region'], p['sym'])
        PAGES[k] = (now(), p)
        PAGES.move_to_end(k)
        while len(PAGES) > PAGES_MAX:
            PAGES.popitem(last=False)


def remembered(region, sym):
    """Последняя удачная страница номера: из памяти, а после перезапуска — у номеров под слежением. -> (когда, p)."""
    with PAGES_LOCK:
        if (region, sym) in PAGES:
            return PAGES[(region, sym)]
    with S.lock:
        e = S.d['watch'].get(wkey(region, sym))
        return (dt.datetime.fromisoformat(e['page_at']), e['page']) if e and e.get('page') else None


def stale_note(when):
    """Подпись к карточке из памяти: портал не ответил, данные на такое-то время."""
    at = when.strftime('%H:%M' if when.date() == now().date() else '%d.%m %H:%M')
    since = down_since()
    return ('⚠️ Портал nomer.srs.kg не отвечает с %s — показываю, что было на %s. Обновлю, когда оживёт: нажми «🔄 Обновить».'
            % (since, at) if since else '⚠️ Портал не ответил — показываю, что было на %s. Обнови через минуту.' % at)


def send_card(cid, region, sym, extra=None, p=None):
    """Прислать карточку номера. -> (страница номера, карточка) или (None, None). Портал не ответил — карточка из
    последней удачной страницы с пометкой, когда она прочитана; тогда тоже (None, None): по старой странице слежение
    не обновляем."""
    stale = None
    try:
        p = p or srs.fetch_plate(region, sym)
    except Exception as e:
        log('fetch', region, sym, e)
        old = remembered(region, sym)
        if not old:
            say(cid, fail_text())
            return None, None
        stale, p = old
        extra = stale_note(stale) + ('\n\n' + extra if extra else '')
    if not p['ok']:
        say(cid, '<b>%s KG %s %s</b>\n%s' % (region, sym[:3], sym[3:], html.escape(p['msg'])))
        return None, None
    if not stale:
        remember(p)
    p, c = _send_card(cid, p, extra)
    return (None, None) if stale else (p, c)


def _send_card(cid, p, extra):
    sym = p['sym']
    t = now()
    c = card.build(p, t)
    c['beauty'] = nice.beauty(sym)
    cap = card.caption(c, extra)
    kb = {'inline_keyboard': keyboard(c, cid)}
    if S.chat(cid).get('mode') != 'photo' and time.time() > WIDGET_OFF[0]:
        doc, z = render.widget(c, t)
        if z <= 4096:
            r = tg('sendWidget', {'chat_id': cid, 'html': doc, 'caption': cap, 'parse_mode': 'HTML', 'reply_markup': kb})
            if r.get('ok'):
                return p, c
            log('sendWidget', cid, r.get('description'))
            if 'WIDGET_NOT_ALLOWED' in (r.get('description') or ''):
                WIDGET_OFF[0] = time.time() + 6 * 3600
    img = render.png(c, t)
    if img:
        r = tg('sendPhoto', {'chat_id': cid, 'caption': cap, 'parse_mode': 'HTML', 'reply_markup': kb},
               files={'photo': ('%s.png' % sym, img, 'image/png')})
        if r.get('ok'):
            return p, c
        log('sendPhoto', cid, r.get('description'))
    say(cid, cap, kb['inline_keyboard'])
    return p, c


NAME_RULES = ('Всё после /name — это имя: <code>/name LEXUS</code>, <code>/name VIP 01</code>, кириллицей — '
              '<code>/name Нарын</code>. Регион — из настройки чата, сменить: /region. По правилам — латинские буквы и цифры, от 2 до %d знаков (пробел не считается), '
              'в начале не меньше двух букв.' % NAME_MAX)


def send_name(cid, region, raw, o0=False, mid=None):
    """Именной номер картинкой — как он будет выглядеть. Проверить его на портале нельзя: там только 3 цифры + 3 буквы.

    o0 — буква O в виде нуля без черты; переключается кнопкой под картинкой (mid — это сообщение, меняем картинку в нём).
    """
    name = name_text(raw)
    if not name:
        return say(cid, 'Нарисовать могу только буквы, цифры и пробелы, до %d знаков. %s' % (NAME_DRAW, NAME_RULES))
    src = ' (из «%s»)' % html.escape(' '.join(raw.split())) if CYR_ANY.search(raw.upper()) else ''
    cap = '<b>Именной номер %s</b>%s · регион %s — примерно так он будет выглядеть.' % (html.escape(name), src, region)
    breaks = name_breaks(name)
    if breaks:
        cap += '\n\n⚠️ <b>По правилам такой не дадут:</b> %s.' % '; '.join(breaks)
    sold = SOLD_NAMES.get(name.replace(' ', ''))
    if sold:
        cap += ('\n\n⛔ <b>Уже продан: %s KG %s</b> (по сообщению ГРС от %s; проданные позже бот не знает). Такой не дадут.'
                % (sold[0], html.escape(sold[1]), SOLD_AT))
    cap += ('\n\nПравила (постановление Кабмина №760 от 27.11.2025): латинские буквы и цифры, от 2 до 7 знаков, в начале '
            'не меньше двух букв. Откажут, если имя уже выдано или похоже на выданное, похоже на обычный госномер, содержит '
            'сокращение госоргана, мат или призыв к насилию. Цена — 100 000 сом.\n\n'
            'Свободно ли имя, онлайн не проверить: база выданных есть только в Центре. ' + CENTER + '.')
    rows = []
    if 'O' in name:
        o0 = bool(o0)
        cap += '\n\nБуква O нарисована как ноль, только без черты.' if o0 else ''
        rows.append([{'text': '🔤 O обычная' if o0 else '0️⃣ O как ноль, без черты',
                      'callback_data': 'n|%s|%d|%s' % (region, not o0, name)}])
    var = [{'text': '🔁 %s%s' % (v, ' ⛔' if v.replace(' ', '') in SOLD_NAMES else ''), 'callback_data': 'v|%s|%s' % (region, v)}
           for v in name_variants(raw, name)]
    rows += [var[i:i + 2] for i in range(0, len(var), 2)]
    rows.append([{'text': '📎 Файлом, без сжатия', 'callback_data': 'N|%s|%d|%s' % (region, bool(o0), name)}])
    kb = {'inline_keyboard': rows}
    img = render.name_png(region, name, o0=o0)
    if img:
        photo = {'photo': ('%s.png' % name.replace(' ', '_'), img, 'image/png')}
        if mid:
            r = tg('editMessageMedia', {'chat_id': cid, 'message_id': mid, 'reply_markup': kb, 'media': {
                'type': 'photo', 'media': 'attach://photo', 'caption': cap, 'parse_mode': 'HTML'}}, files=photo)
        else:
            r = tg('sendPhoto', dict({'chat_id': cid, 'caption': cap, 'parse_mode': 'HTML'}, **({'reply_markup': kb} if kb else {})),
                   files=photo)
        if r.get('ok'):
            return
        log('sendPhoto', cid, r.get('description'))
        if mid:
            return
    say(cid, cap)


NAME_FILE_W = 2000      # ширина картинки файлом: Telegram её не сжимает — для печати и аватарки


def send_name_file(cid, region, name, o0):
    """Именной номер файлом (документом): Telegram не пережимает его в JPEG, края остаются чёткими."""
    img = render.name_png(region, name, o0=o0, width=NAME_FILE_W)
    if not img:
        return say(cid, 'Картинку сейчас не нарисовать.')
    cap = '<b>%s</b> · регион %s — %d px, без сжатия.' % (html.escape(name), region, NAME_FILE_W)
    r = tg('sendDocument', {'chat_id': cid, 'parse_mode': 'HTML', 'caption': cap},
           files={'document': ('%s_%s.png' % (region, name.replace(' ', '_')), img, 'image/png')})
    if not r.get('ok'):
        log('sendDocument', cid, r.get('description'))


def cmd_name(cid, region, arg):
    """/name LEXUS — всё после команды и есть имя (и «01 KG» тоже); регион — из настройки чата (/region).
    /name без текста — ждём текст следующим сообщением."""
    if arg.strip():
        return send_name(cid, region, arg)
    NAME_WAIT[cid] = time.time()
    say(cid, 'Напиши, какой именной номер показать — регион %s и KG уже стоят слева на знаке. %s' % (region, NAME_RULES))


# ---------- слежение за номером ----------

def refresh_entry(e, p, c):
    e['page'], e['page_at'] = p, now().isoformat()      # портал ляжет — карточку покажем из неё
    e['snap'] = card.snapshot(p, c)
    e['hot'] = [x.isoformat() for x in c['hot']]
    e['title'] = c['title']
    e['head'] = c['head']
    S.touch()


def delay_for(e, t):
    """Через сколько секунд проверить номер снова: чем ближе важный момент, тем чаще."""
    d = IDLE * stretch()
    for iso in e.get('hot', []):
        gap = (t - dt.datetime.fromisoformat(iso)).total_seconds()      # <0 — до момента
        if -45 <= gap <= 180:
            d = min(d, 2)
        elif 180 < gap <= 900:
            d = min(d, 10)
        elif 900 < gap <= 6 * 3600:
            d = min(d, 120)
        elif -600 <= gap < -45:
            d = min(d, 30)
        elif gap < -600:
            d = min(d, max(30, -gap - 600))     # не проспать начало частых проверок
    return d


def watch_prio(e, t):
    """Горячие минуты номера — вперёд людей и фона: 111 HAH бронируют в 00:01. Остальное время — фон."""
    return srs.HOT if delay_for(e, t) <= 30 else srs.BACK


def stretch():
    """Во сколько раз растянуть обычные проверки, чтобы все вместе они не брали у портала больше BG_RATE."""
    with S.lock:
        n, m = len(S.d['watch']), len(S.d['masks'])
    return max(1.0, (n / IDLE + m / MASK_IDLE) / BG_RATE)


def add_watch(cid, region, sym, p, c):
    """-> '' или почему не взяли."""
    with S.lock:
        mine = sum(1 for e in S.d['watch'].values() if cid in e['chats'])
        if mine >= MAX_WATCH:
            return 'Уже %d номеров — убери лишние в /list' % MAX_WATCH
        if wkey(region, sym) not in S.d['watch'] and len(S.d['watch']) >= MAX_WATCH_ALL:
            log('FULL watch', len(S.d['watch']))
            return 'Бот уже следит за %d номерами — больше портал не потянет' % MAX_WATCH_ALL
        e = S.d['watch'].setdefault(wkey(region, sym), {'region': region, 'sym': sym, 'chats': [], 'rem': {}, 'next': 0})
        if cid not in e['chats']:
            e['chats'].append(cid)
        refresh_entry(e, p, c)
        e['next'] = time.time() + delay_for(e, now())
    return ''


def drop_watch(cid, region, sym):
    with S.lock:
        k = wkey(region, sym)
        e = S.d['watch'].get(k)
        if e and cid in e['chats']:
            e['chats'].remove(cid)
            if not e['chats']:
                del S.d['watch'][k]
            S.touch()
            return True
    return False


def watch_note(c):
    t = now()
    if c['state'] in ('in_auction', 'waiting'):
        when = ('по прогнозу %s в 00:00' % card.dm(c['rel'], t)) if c['rel'] else 'дату пока не посчитать'
        return ('🔔 Слежу за <b>%s</b>. Напишу, как только выйдет без аукциона (%s): за 3 часа, за 10 минут '
                'и в ту же минуту. Ещё сообщу о новых торгах и если на них запишутся участники.' % (c['title'], when))
    if c['state'] == 'booked':
        return ('🔔 Слежу за <b>%s</b>. К сроку оплаты брони проверяю страницу каждые 2 секунды — '
                'освободится, сразу напишу.' % c['title'])
    if c['state'] == 'idle':
        return ('🔔 Слежу за <b>%s</b>. Напишу, когда по нему назначат торги, а потом — когда он выйдет '
                'без аукциона.' % c['title'])
    return '🔔 Слежу за <b>%s</b>. Напишу, когда его забронируют, купят или изменится цена.' % c['title']


def link_kb(e):
    return [[{'text': '🌐 Страница номера', 'url': srs.plate_url(e['region'], e['sym'])},
             {'text': '📋 Карточка', 'callback_data': 'c|%s|%s' % (e['region'], e['sym'])}]]


def remind(e, t):
    """Напоминания за 3 часа и за 10 минут до важного момента. -> [(чат, текст, кнопки)], слать вне замка."""
    out = []
    for iso in e.get('hot', []):
        T = dt.datetime.fromisoformat(iso)
        left = (T - t).total_seconds()
        sent = e.setdefault('rem', {}).setdefault(iso, [])
        kind = None
        if 3 * 3600 - 1200 <= left <= 3 * 3600 and '3h' not in sent:
            kind = '3h'
        elif 30 <= left <= 600 and '10m' not in sent:
            kind = '10m'
        if not kind:
            continue
        sent.append(kind)
        S.touch()
        mins = round(left / 60)
        left_txt = 'через %d мин' % mins if mins < 90 else 'через %d ч' % round(mins / 60)
        st = (e.get('snap') or {}).get('status')
        if st == 'booked':
            text = ('⏰ <b>%s</b>: срок оплаты брони истекает в %s (%s). Не оплатят — номер освободится, напишу сразу.'
                    % (e['title'], T.strftime('%H:%M'), left_txt))
        else:
            text = ('⏰ <b>%s</b> по прогнозу выходит без аукциона в %s (%s). Войди в кабинет портала заранее — '
                    'напишу, как только номер откроется.' % (e['title'], T.strftime('%d.%m %H:%M'), left_txt))
        out += [(cid, text, link_kb(e)) for cid in e['chats']]
    return out


def check_watch(key):
    """Одна проверка номера: страница, сравнение со снимком, сообщения."""
    with S.lock:
        e = S.d['watch'].get(key)
        if not e:
            return
        region, sym, old = e['region'], e['sym'], e.get('snap')
    t = now()
    try:
        p = srs.fetch_plate(region, sym, timeout=12, tries=2)
    except Exception as ex:
        with S.lock:
            e = S.d['watch'].get(key)
            if e:
                e['busy'] = False
                e['next'] = time.time() + min(60, max(3, delay_for(e, t)))
        if not quiet():
            log('watch fetch', key, ex)
        return
    with S.lock:
        e = S.d['watch'].get(key)
        if not e:
            return
        e['busy'] = False
        if not p['ok']:
            e['next'] = time.time() + IDLE * stretch()
            return
        c = card.build(p, t)
        new = card.snapshot(p, c)
        msgs = card.changes(old, new, p, c, t)
        chats = list(e['chats'])
        refresh_entry(e, p, c)
        e['next'] = time.time() + delay_for(e, t)
        sold = new['status'] == 'sold'
        if sold:
            del S.d['watch'][key]
            S.touch()
    if msgs:
        bump('change', len(msgs))
    for loud, text in msgs:
        log('CHANGE', key, re.sub(r'<[^>]+>', '', text))
        for cid in chats:
            say(cid, text, link_kb({'region': region, 'sym': sym}), silent=not loud)


# ---------- маски: свободные номера без аукциона ----------

def mkey(region, digits, series):
    return '%s|%s|%s' % (region, digits, series)


def mask_delay(t):
    secs = t.hour * 3600 + t.minute * 60 + t.second
    if secs < 360:                       # 00:00–00:06 — номера выходят в полночь
        with S.lock:
            return max(40, len(S.d['masks']) / NIGHT_MASK_RATE)
    return min(MASK_IDLE * stretch(), 86400 - secs + 8)


def check_mask(key):
    with S.lock:
        e = S.d['masks'].get(key)
        if not e:
            return
        region, digits, series = key.split('|')
    try:
        cur = srs.fetch_free(region, digits, series)
    except Exception as ex:
        with S.lock:
            e = S.d['masks'].get(key)
            if e:
                e['busy'] = False
                e['next'] = time.time() + (300 if quiet() else 120)
        if not quiet():
            log('mask fetch', key, ex)
        return
    with S.lock:
        e = S.d['masks'].get(key)
        if not e:
            return
        e['busy'] = False
        seen = e.get('seen')
        caps = dict(e.get('cap') or {})
        e['seen'] = cur
        e['next'] = time.time() + mask_delay(now())
        chats = list(e['chats'])
        S.touch()
    if seen is None:
        return
    fresh = sorted(k for k in cur if k not in seen)
    cheaper = sorted(k for k in cur if k in seen and 0 < cur[k] < (seen[k] or 0))      # уценка: 80% -> 50%
    if fresh or cheaper:
        log('MASK', key, fresh, cheaper)
    for cid in chats:
        cap = caps.get(str(cid))
        if cap:     # с потолком цены: новые не дороже него и те, что подешевели до него
            items = [k for k in fresh if cur[k] <= cap] + [k for k in cheaper if cur[k] <= cap < seen[k]]
        else:
            items = fresh
        if items:
            bump('mask')
            say(cid, *mask_message(region, digits, series, items, cur, seen, cap))


def mask_message(region, digits, series, items, cur, seen, cap):
    """Сообщение маски: новые свободные номера (и подешевевшие — у маски с потолком цены). -> (текст, кнопки)."""
    lines = ['• %s — %s сом%s' % (card.pcmd(region, s), card.money(cur[s]),
                                   ' (было %s)' % card.money(seen[s]) if s in seen else '') for s in items[:15]]
    if len(items) > 15:
        lines.append('… и ещё %d' % (len(items) - 15))
    text = '🟢 <b>Свободны без аукциона</b> · маска %s%s\n%s' % (
        mask_title(region, digits, series), ' до %s сом' % card.money(cap) if cap else '', '\n'.join(lines))
    kb = [[{'text': '%s %s' % (s[:3], s[3:]), 'callback_data': 'c|%s|%s' % (region, s)} for s in items[i:i + 3]]
          for i in range(0, min(len(items), 6), 3)]
    return text, kb


PRICES_EVERY = 7 * 86400      # прайс-лист (какие цифры аукционные) перечитываем раз в неделю


def refresh_prices(_key=None):
    try:
        table = series.fetch_price_table()
    except Exception as e:
        table = None
        log('прайс-лист не прочитан:', e)
    digs = list(table) if table else None
    with S.lock:
        was = S.d.get('prices') or {}
        old = was.get('auction')
        # не вышло — повторим через сутки, а пока живём на прежнем списке
        S.d['prices'] = {'at': time.time() if digs else time.time() - PRICES_EVERY + 86400,
                         'auction': digs or old or series.AUCTION_DIGITS,
                         'start': table or was.get('start') or series.AUCTION_START}
        S.touch()
    if digs:
        log('прайс-лист: аукционных цифр %d%s' % (len(digs), '' if digs == (old or digs) else ' — список изменился'))


DOWN = {'told': None}       # о каком сбое портала (время начала) уже написали владельцу


def portal_alert():
    """Портал молчит дольше DOWN_ALERT — один раз написать владельцу; ожил — написать, сколько молчал."""
    d = srs.down_info()
    if d and DOWN['told'] is None and time.time() - d[0] > DOWN_ALERT:
        DOWN['told'] = d[0]
        log('ПОРТАЛ НЕ ОТВЕЧАЕТ с', down_since(), d[1])
        say(ADMIN, '⚠️ Портал nomer.srs.kg не отвечает с %s: <code>%s</code>\nСлежение и маски пробуют дальше, '
                   'реже. Напишу, когда оживёт.' % (down_since(), html.escape(d[1])))
    elif not d and DOWN['told'] is not None:
        mins = round((time.time() - DOWN['told']) / 60)
        DOWN['told'] = None
        took = '%d мин' % mins if mins < 120 else '%d ч %d мин' % divmod(mins, 60)
        bump('down', mins)
        log('портал снова отвечает, молчал', took)
        say(ADMIN, '✅ Портал nomer.srs.kg снова отвечает. Не отвечал %s.' % took)


def rss_mb():
    try:
        for line in open('/proc/self/status'):
            if line.startswith('VmRSS'):
                return int(line.split()[1]) // 1024
    except OSError:
        return None


def housekeeping():
    """Раз в час: выбросить старые списки из памяти и вернуть системе освободившуюся память."""
    t = time.time()
    for k, v in list(LISTS.items()):
        if t - v[0] > 3600:
            LISTS.pop(k, None)
    for k, v in list(NICE.items()):
        if t - v[0] > 3600:
            NICE.pop(k, None)
    for k, v in list(BRON_LIST.items()):
        if t - v[0] > 3600:
            BRON_LIST.pop(k, None)
    try:
        # Сам Python память ОС почти не отдаёт, а куски, освобождённые в разных потоках, оседают в разных «аренах»
        # glibc. 24.11–08.12.2026 бот вырос с 18 до 147 МБ. Здесь отдаём свободное обратно.
        ctypes.CDLL('libc.so.6').malloc_trim(0)
    except (OSError, AttributeError):
        pass                # не Linux
    mb = rss_mb()
    if mb is not None:
        log('MEM %d МБ' % mb)
    plate_font()            # при запуске портал мог лежать — пробуем ещё раз


def watcher():
    pool = ThreadPoolExecutor(4)
    soon_pool = ThreadPoolExecutor(1)       # календарь и сводки: долгие задачи по одной
    # Маски — в своей очереди: в 00:00 они срабатывают все разом, а номера в эту минуту проверяются раз в 2 с
    # и ждать за масками не должны. Проверка маски — один запрос, 0,4 с с машины; если портал в полночь тормозит,
    # два потока не дадут маскам занять больше половины из четырёх запросов в секунду.
    mask_pool = ThreadPoolExecutor(2)
    # Горячие проверки — в своём пуле: в общем они ждали бы за обычными, которые стоят в очереди к порталу последними.
    # Четыре потока — это 8 номеров раз в 2 с, весь портал.
    hot_pool = ThreadPoolExecutor(4)
    srs.set_prio(srs.BACK)      # всё, что цикл делает сам и отдаёт в пулы через carry, — фон

    def run(fn, key, p=srs.BACK):
        try:
            with srs.priority(p):
                fn(key)
        except Exception:
            log('watcher', key, traceback.format_exc())
            bump('err')
            with S.lock:
                e = S.d['watch'].get(key) or S.d['masks'].get(key)
                if e:
                    e['busy'] = False
                    e['next'] = time.time() + 60

    for e in list(S.d['watch'].values()) + list(S.d['masks'].values()):
        e['busy'] = False
    saved = kept = time.time()
    prices_busy = [False]
    while True:
        try:
            t, ts = now(), time.time()
            notes = []
            with S.lock:
                for key, e in list(S.d['watch'].items()):
                    notes += remind(e, t)
                    if not e.get('busy') and ts >= e.get('next', 0):
                        e['busy'] = True
                        p = watch_prio(e, t)
                        (hot_pool if p == srs.HOT else pool).submit(run, check_watch, key, p)
                for key, e in list(S.d['masks'].items()):
                    if not e.get('busy') and ts >= e.get('next', 0):
                        e['busy'] = True
                        mask_pool.submit(run, check_mask, key)
            for cid, text, kb in notes:
                say(cid, text, kb)
            if srs.warm_due():
                pool.submit(srs.carry(srs.warm))
            if ts - (S.d.get('prices') or {}).get('at', 0) > PRICES_EVERY and not prices_busy[0]:
                prices_busy[0] = True
                pool.submit(srs.carry(lambda: (refresh_prices(), prices_busy.__setitem__(0, False))))
            if ts - saved > 5:
                S.save()
                saved = ts
            portal_alert()
            soon_tick(t, soon_pool)
            owner_tick(t, pool)
            if ts - kept > 3600:
                kept = ts
                housekeeping()
        except Exception:
            log('watcher loop', traceback.format_exc())
            bump('err')
        time.sleep(1)


# ---------- команды ----------

HELP = (
    '<b>Номера</b> — госномера с портала nomer.srs.kg.\n\n'
    'Пришли номер — <code>888 KYH</code>, <code>01 777 LVS</code>, можно несколько через пробел. '
    'Покажу номер, его статус и, если он на аукционе, график: прошедшие торги, будущие попытки и дату, '
    'когда он выйдет без аукциона.\n\n'
    '🌍 Регион по умолчанию сейчас — <b>%s</b>, сменить — /region. В нём ищу, когда регион не указан; '
    'разово другой — <code>02 888 KYH</code>, <code>02 EEF</code>, <code>02 777</code>.\n\n'
    '🔔 <b>Следить</b> под карточкой — напишу, когда номер выйдет без аукциона (за 3 часа, за 10 минут и '
    'в ту же минуту), когда освободится бронь, когда его купят.\n\n'
    'Пришли три буквы — <code>EEF</code> — покажу всю серию: свободные без аукциона, номера на торгах и между '
    'торгами, сгруппированно по цене и датам. Пришли три цифры — <code>777</code> — покажу все номера с ними: '
    'свободные, забронированные и те, что на торгах; длинный список листается кнопками. '
    'Номера в списках нажимаются: /777EEF — карточка, /EEF — серия, /777 — цифры. Такие ссылки без региона — '
    'всегда 01 (Бишкек), другой регион пишется в самой ссылке: /02_777EEF, /02_777.\n\n'
    'У серии есть кнопка «Все перестановки»: <code>VVY</code>, <code>VYV</code> и <code>YVV</code> одним списком.\n\n'
    '/soon — какие номера выйдут без аукциона в ближайшие дни, по ночам. Там же можно включить сводку: в 21:00 — '
    'что выходит этой ночью, после 00:00 — что вышло и что уже забронировали.\n'
    '/blat — красивые номера, которые можно купить прямо сейчас: лучшие, недорогие, зеркальные, слова, имена, авто, '
    'а также красивые из тех, что скоро выйдут\n'
    '/half — какие номера скоро подешевеют вдвое (через 6 месяцев после выхода без аукциона)\n'
    '/bron — брони, которые могут сгореть: забронированные номера и до какого часа их должны оплатить\n'
    '/pick Тимур 07.03.1995 — свободные номера с буквами из имени и цифрами из даты\n'
    '/all 777KYH — тот же номер во всех регионах (кнопка есть и под карточкой); там же «Похожие свободные» — те же '
    'буквы с другими цифрами и наоборот — и «Поделиться»\n'
    '/name LEXUS — как будет выглядеть именной номер, можно и кириллицей: <code>/name Нарын</code>\n'
    '/sub 777 — сообщать о любых свободных номерах без аукциона с цифрами 777. '
    'Ещё так: <code>/sub HAH</code>, <code>/sub 02 001</code>, <code>/sub 777 HAH</code>; с потолком цены — '
    '<code>/sub 777 до 30000</code>: напишу и когда номер подешевеет до неё\n'
    '/list — за чем слежу, там же отписка\n'
    '/region — регион по умолчанию\n'
    '/mode — карточка виджетом или картинкой'
)


def region_of(cid):
    return S.chat(cid).get('region') or DEFAULT_REGION


def region_title(region):
    return '%s %s' % (region, srs.REGIONS[region])


def cmd_region(cid, arg='', intro=None):
    m = re.fullmatch(r'0?([1-9])', arg.strip())
    if m:
        return set_region(cid, '0' + m.group(1))
    cur = region_of(cid)
    marks = [{'text': ('✅ ' if r == cur else '') + region_title(r), 'callback_data': 'g|' + r} for r in sorted(srs.REGIONS)]
    say(cid, intro or 'Регион по умолчанию — <b>%s</b>. В нём ищу, когда пишешь номер, серию или цифры без региона. '
                      'Выбери другой:' % region_title(cur), [marks[i:i + 2] for i in range(0, len(marks), 2)])


def set_region(cid, region, mid=None):
    with S.lock:
        S.chat(cid)['region'] = region
        S.touch()
    show(cid, mid, '✅ Регион по умолчанию — <b>%s</b>\nТеперь <code>888 KYH</code>, <code>EEF</code>, <code>777</code> и '
                   '/sub без региона — это %s. Разово другой регион: <code>0%d 888 KYH</code>. Сменить: /region'
         % (region_title(region), region, 2 if region == '01' else 1))


def cmd_list(cid):
    with S.lock:
        ws = [(k, e) for k, e in S.d['watch'].items() if cid in e['chats']]
        ms = {k: (e.get('cap') or {}).get(str(cid)) for k, e in S.d['masks'].items() if cid in e['chats']}
    if not ws and not ms:
        return say(cid, 'Пока ни за чем не слежу. Пришли номер и нажми «🔔 Следить» или подпишись на маску: /sub 777')
    t = now()
    lines, kb = [], []
    if ws:
        lines.append('<b>Номера</b>')
        for k, e in sorted(ws):
            hot = ''
            fut = [dt.datetime.fromisoformat(x) for x in e.get('hot', []) if dt.datetime.fromisoformat(x) > t]
            if fut:
                hot = ' · ловлю %s' % card.dm(min(fut), t, True)
            lines.append('• %s — %s%s' % (card.pcmd(e['region'], e['sym']), html.escape(e.get('head', '')), hot))
            kb.append([{'text': '📋 %s' % e.get('title', k)[6:], 'callback_data': 'c|%s|%s' % (e['region'], e['sym'])},
                       {'text': '✖ убрать', 'callback_data': 'u|%s|%s' % (e['region'], e['sym'])}])
    if ms:
        lines.append('\n<b>Маски</b> — свободные без аукциона')
        for k in sorted(ms):
            r_, d_, s_ = k.split('|')
            full = (' — вся серия %s' % card.scmd(r_, s_) if s_ and not d_ else
                    ' — все номера %s' % card.scmd(r_, d_) if d_ and not s_ else '')
            cap = ' · до %s сом' % card.money(ms[k]) if ms[k] else ''
            lines.append('• %s%s%s' % (mask_title(r_, d_, s_), cap, full))
            kb.append([{'text': '✖ маска %s' % mask_title(*k.split('|')), 'callback_data': 'x|' + k}])
    say(cid, '\n'.join(lines).strip(), kb)


# Потолок цены у маски: «/sub 777 до 30 000», «/sub 777 30000», «/sub 777 до 30к». Число через пробел («30 000») — только
# после «до», иначе «/sub 02 001» стало бы ценой.
CAP = re.compile(r'(?:^|\s)(?:(?:до|<=?|≤)\s*(\d{1,3}(?:[ \u00a0]\d{3})+|\d+\s*[кk]?)|(\d{4,8}|\d{1,4}\s*[кk]))'
                 r'\s*(?:сом|с)?\.?\s*$', re.I)


def split_cap(arg):
    """-> (маска без цены, потолок цены или None)."""
    m = CAP.search(arg or '')
    if not m:
        return arg, None
    raw = re.sub(r'\s', '', (m.group(1) or m.group(2)).lower())
    return arg[:m.start()].strip(), int(re.sub(r'\D', '', raw)) * (1000 if raw[-1] in 'кk' else 1)


def cmd_sub(cid, arg):
    arg, cap = split_cap(arg)
    m = parse_mask(arg, region_of(cid))
    if not m:
        return say(cid, 'Маска — три цифры и/или три буквы, перед ними можно регион, после — потолок цены:\n'
                        '<code>/sub 777</code> · <code>/sub HAH</code> · <code>/sub 02 001</code> · <code>/sub 777 HAH</code> · '
                        '<code>/sub 777 до 30000</code>')
    key = mkey(*m)
    with S.lock:
        if sum(1 for e in S.d['masks'].values() if cid in e['chats']) >= MAX_MASKS and key not in S.d['masks']:
            return say(cid, 'Масок уже %d — убери лишние в /list.' % MAX_MASKS)
        if key not in S.d['masks'] and len(S.d['masks']) >= MAX_MASKS_ALL:
            log('FULL masks', len(S.d['masks']))
            return say(cid, 'Бот уже проверяет %d масок — больше портал не потянет. Можно подписаться на маску, '
                            'которую уже кто-то проверяет, или следить за отдельными номерами.' % MAX_MASKS_ALL)
    try:
        cur = srs.fetch_free(*m)
    except Exception as ex:
        if 'широкая' in str(ex):
            return say(cid, 'Не получилось открыть список: %s' % html.escape(str(ex)))
        return say(cid, fail_text())
    with S.lock:
        e = S.d['masks'].setdefault(key, {'chats': [], 'seen': None, 'next': 0})
        if cid not in e['chats']:
            e['chats'].append(cid)
        caps = e.setdefault('cap', {})
        if cap:
            caps[str(cid)] = cap
        else:
            caps.pop(str(cid), None)
        if not caps:
            e.pop('cap')
        e['seen'] = cur
        e['next'] = time.time() + mask_delay(now())
        S.touch()
    if cap:
        lines = ['🔔 Маска <b>%s до %s сом</b>: напишу, когда появится свободный номер без аукциона не дороже этой '
                 'цены или когда номер подешевеет до неё. Проверяю каждые 15 минут, а сразу после полуночи — каждые 40 '
                 'секунд.' % (mask_title(*m), card.money(cap))]
        cur = {s: v for s, v in cur.items() if v <= cap}
    else:
        lines = ['🔔 Маска <b>%s</b>: напишу, когда появится свободный номер без аукциона. '
                 'Проверяю каждые 15 минут, а сразу после полуночи — каждые 40 секунд.' % mask_title(*m)]
    if cur:
        lines.append('\nСейчас свободны (%d%s):' % (len(cur), ', до %s сом' % card.money(cap) if cap else ''))
        lines += ['• %s — %s сом' % (card.pcmd(m[0], s), card.money(v)) for s, v in sorted(cur.items())[:12]]
        if len(cur) > 12:
            lines.append('… и ещё %d' % (len(cur) - 12))
    else:
        lines.append('Сейчас свободных%s нет.' % (' по такой цене' if cap else ''))
    say(cid, '\n'.join(lines))


LISTS = {}          # (регион, три буквы или три цифры) -> (когда собран, страницы текста)
LIST_TTL = 600
LIST_BUSY = {}      # (регион, ключ) -> Event, пока список собирается: двое попросили разом — портал читаем один раз
LIST_LOCK = threading.Lock()
SERIES_IN = re.compile(r'(?:(0?[1-9])[\s\-_]*)?(?:KG[\s\-]*)?([A-Z]{3})')
DIGITS_IN = re.compile(r'(?:(0?[1-9])(?:[\s\-_]*KG[\s\-_]*|[\s\-_]+))?(\d{3})')     # «01777» не берём: двусмысленно
LIST_KEY = r'[A-Z]{3}\*?|\d{3}'      # VVY* — все перестановки букв VVY одним списком


def auction_digits():
    return (S.d.get('prices') or {}).get('auction') or series.AUCTION_DIGITS


def paginate(text, chars=3800, marks=90):
    """Разрезать список на страницы: в сообщении Telegram помещается 4096 знаков и нажимаются первые 100 выделений."""
    count = lambda s: len(re.findall(r'(?<![<\w])/\w|<b>', s))     # команды-номера и жирный
    lines = text.split('\n')
    pages, cur, head = [], [], None
    for line in lines:
        if cur and (sum(len(x) + 1 for x in cur) + len(line) > chars or sum(map(count, cur)) + count(line) > marks):
            carry = []
            while len(cur) > 1 and not cur[-1].startswith('  '):   # заголовки без строк под ними уносим на новую страницу
                carry.insert(0, cur.pop())
            pages.append(cur)
            cur = [lines[0]] + carry
            if line.startswith('  ') and head and head not in carry:    # страница рвёт группу — повторяем её заголовок
                cur.append('… ' + head.strip())
        if line.strip() and not line.startswith('  '):
            head = line
        cur.append(line)
    pages.append(cur)
    return ['\n'.join(p).strip() for p in pages]


def list_kb(region, key, n, total):
    rows = []
    if total > 1:
        turn = lambda to, text: {'text': text, 'callback_data': 'p|%s|%s|%d' % (region, key, to)}
        rows.append(([turn(n - 1, '◂ стр. %d' % n)] if n else [])
                    + ([turn(n + 1, 'стр. %d из %d ▸' % (n + 2, total))] if n + 1 < total else []))
    if key.endswith('*'):
        return rows + [[{'text': '🔄 Обновить', 'callback_data': 's|%s|%s' % (region, key)}]]
    rows.append([{'text': '🔔 Сообщать о свободных %s' % key, 'callback_data': 'm|%s|%s' % (region, key)},
                 {'text': '🔄 Обновить', 'callback_data': 's|%s|%s' % (region, key)}])
    n = len(series.perms(key)) if key.isalpha() else 1
    if n > 1:
        rows.append([{'text': '🔀 Все %d перестановки %s одним списком' % (n, key), 'callback_data': 's|%s|%s*' % (region, key)}])
    return rows


def show(cid, mid, text, kb=None):
    """Показать текст в сообщении mid; нет его или правка не прошла — новым сообщением."""
    if mid:
        p = {'chat_id': cid, 'message_id': mid, 'text': text, 'parse_mode': 'HTML', 'disable_web_page_preview': True}
        if kb:
            p['reply_markup'] = {'inline_keyboard': kb}
        r = tg('editMessageText', p)
        if r.get('ok') or 'not modified' in (r.get('description') or ''):
            return
    say(cid, text, kb)


def send_list(cid, region, key, fresh=False, page=0, mid=None):
    """Список номеров: key — три буквы (серия) или три цифры (все номера с ними). mid — сообщение, которое листаем."""
    hit = LISTS.get((region, key))
    if not hit or (mid is None and time.time() - hit[0] > (60 if fresh else LIST_TTL)):
        perm = key.endswith('*')
        wait = ('🔎 Перестановки <b>%s</b>: %d серий по 40 страниц портала, это до полутора минут…'
                % (key[:3], len(series.perms(key[:3]))) if perm else
                '🔎 Серия <b>%s</b>: читаю около 40 страниц портала, это 10–15 секунд…' % key if key.isalpha() else
                '🔎 Цифры <b>%s</b>: читаю списки портала. Обычно это несколько секунд, а если на торгах сотни '
                'номеров — до минуты…' % key)
        if mid:
            show(cid, mid, wait)
        else:
            mid = (say(cid, wait).get('result') or {}).get('message_id')
        t0 = time.time()
        with LIST_LOCK:
            ev = LIST_BUSY.get((region, key))
            mine = ev is None
            if mine:
                ev = LIST_BUSY[(region, key)] = threading.Event()
                ev.t0 = t0
        if not mine:
            # тот же список уже собирает другой запрос — ждём его, а не читаем портал второй раз
            ev.wait(600)
            hit = LISTS.get((region, key))
            if not hit or hit[0] < ev.t0:
                return show(cid, mid, fail_text())
            log('LIST', region, key, 'ждал готовый %.1f с' % (time.time() - t0))
        else:
            try:
                t = now()

                def early(part):    # свободные пришли раньше аукционных — показываем их сразу, потом дописываем
                    try:
                        show(cid, mid, paginate(series.fmt(region, key, part, t))[0])
                    except Exception as e:
                        log('list early', region, key, e)
                early = early if mid else None
                data = (series.collect_perms(region, key[:3], t, auction_digits()) if perm else
                        series.collect(region, key, t, auction_digits(), on_free=early) if key.isalpha() else
                        series.collect_digits(region, key, t, on_free=early))
                hit = (time.time(), paginate(series.fmt(region, key, data, t)))
                log('LIST', region, key, '%.1f с, страниц %d' % (time.time() - t0, len(hit[1])))
                if len(LISTS) >= 300:
                    LISTS.pop(min(LISTS, key=lambda k: LISTS[k][0]))
                LISTS[(region, key)] = hit
            except Exception as e:
                log('list', region, key, e)
                return show(cid, mid, fail_text())
            finally:
                with LIST_LOCK:
                    LIST_BUSY.pop((region, key), None)
                ev.set()
    pages = hit[1]
    page = max(0, min(page, len(pages) - 1))
    show(cid, mid, pages[page], list_kb(region, key, page, len(pages)))


NICE = {}           # регион -> (когда собран, время для подписи, все свободные номера)
NICE_TTL = 1800     # на подборке красивых номеров это не страшно: днём их покупают редко, рядом кнопка «Обновить»
NICE_LOCK = threading.Lock()    # двое попросили разом — портал читаем один раз
NICE_WORDS = {'блатные', 'блатные номера', 'красивые', 'красивые номера'}


def nice_kb(region, cat, n, total):
    to = lambda c, page, text: {'text': text, 'callback_data': 'b|%s|%s|%d' % (region, c, page)}
    rows = []
    if total > 1:
        rows.append(([to(cat, n - 1, '◂ стр. %d' % n)] if n else [])
                    + ([to(cat, n + 1, 'стр. %d из %d ▸' % (n + 2, total))] if n + 1 < total else []))
    marks = [to(c, 0, ('✅ ' if c == cat else '') + nice.CATS[c][0]) for c in nice.CATS]     # «Скоро» — последней
    rows += [marks[i:i + 2] for i in range(0, len(marks), 2)]
    return rows + [[{'text': '🔄 Обновить', 'callback_data': 'f|%s|%s' % (region, cat)}]]


def send_nice(cid, region, cat='top', page=0, mid=None, fresh=False):
    """Красивые номера из свободной продажи: подборка cat. mid — сообщение, в котором листаем."""
    if cat == 'soon':
        return send_nice_soon(cid, region, page, mid)
    got = nice_free(cid, region, mid, fresh)
    if not got:
        return
    mid, at, free = got
    if cat == 'half':
        return send_half(cid, region, page, mid, at, free)
    pages = nice.pages(region, cat, free, at)
    page = max(0, min(page, len(pages) - 1))
    show(cid, mid, pages[page], nice_kb(region, cat, page, len(pages)))


def nice_free(cid, region, mid=None, fresh=False):
    """Все свободные номера региона — из запаса или с портала (до 40 с, тогда пишем «читаю»).
    -> (сообщение, время списка, {номер: цена}) или None — портал не ответил, человеку уже сказали."""
    ttl = 60 if fresh else NICE_TTL
    old = lambda: region not in NICE or time.time() - NICE[region][0] > ttl
    if old():
        wait = '🔎 Красивые номера: читаю все свободные, это до 40 секунд…'
        if mid:
            show(cid, mid, wait)
        else:
            mid = (say(cid, wait).get('result') or {}).get('message_id')
        try:
            with NICE_LOCK:
                if old():
                    t0 = time.time()
                    free = srs.fetch_all_free(region)
                    NICE[region] = (time.time(), now(), free)
                    log('NICE', region, '%d номеров, %.1f с' % (len(free), time.time() - t0))
        except Exception as e:
            log('nice', region, e)
            show(cid, mid, fail_text())
            return None
    _, at, free = NICE[region]
    return mid, at, free


# ---------- уценка до 50% (/half) ----------

HALF_FILE = os.path.join(DATA, 'half.json')
HALF = {}           # регион -> {номер: {'price', 'start', 'half'}}: страницы номеров за 80% читаются один раз
HALF_LOCK = threading.Lock()
HALF_READ = threading.Lock()
HALF_JOB = {}       # регион -> True, пока фоновый поток дочитывает страницы
HALF_NOW = 40       # столько страниц читаем сразу, пока человек ждёт; остальные — в фоне, по одной в HALF_GAP секунд
HALF_GAP = 3


def half_save():
    """Записать память уценки. Зовётся под HALF_LOCK."""
    os.makedirs(DATA, exist_ok=True)
    with open(HALF_FILE + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(HALF, f, ensure_ascii=False)
    os.replace(HALF_FILE + '.tmp', HALF_FILE)


def half_bg(region, syms, cand):
    """Дочитать страницы кандидатов в фоне — медленно, чтобы не нагружать портал. Портал лёг — бросаем."""
    srs.set_prio(srs.BACK)
    try:
        for i, sym in enumerate(syms):
            if quiet():
                break
            try:
                p = srs.fetch_plate(region, sym, timeout=15, tries=2)
            except Exception:
                p = None
            if p and p['ok']:
                with HALF_LOCK:
                    HALF.setdefault(region, {})[sym] = chance.half_note(p, cand[sym])
                    if i % 50 == 49:
                        half_save()
            time.sleep(HALF_GAP)
        with HALF_LOCK:
            half_save()
        log('HALF фон', region, len(syms))
    finally:
        HALF_JOB.pop(region, None)


def send_half(cid, region, page, mid, at, free):
    """Подборка «Скоро −50%»: номера за 80% стартовой и когда они подешевеют вдвое. Даты — со страниц номеров: новые
    читаем сразу (до HALF_NOW), остальные — в фоне."""
    starts = (S.d.get('prices') or {}).get('start') or series.AUCTION_START
    cand = chance.half_candidates(free, starts)
    # двое попросили разом — страницы читает первый, второй берёт их из памяти
    with HALF_READ:
        with HALF_LOCK:
            if not HALF and os.path.exists(HALF_FILE):
                try:
                    with open(HALF_FILE, encoding='utf-8') as f:
                        HALF.update(json.load(f))
                except (OSError, ValueError):
                    pass
            cache = HALF.setdefault(region, {})
            # подешевел на самом деле — в лог, когда ждали: по этим строкам сверим правило
            for sym, e in cache.items():
                if sym not in cand and e.get('start') and free.get(sym) == round(e['start'] * 0.5):
                    log('HALF уценка', region, sym, 'ждали', (e.get('half') or '?')[:10])
            need = chance.half_need(cand, cache)
        first, rest = need[:HALF_NOW], need[HALF_NOW:]
        if first:
            t0 = time.time()
            wait = '📉 Читаю страницы %d номеров со скидкой, это до минуты…' % len(first)
            if mid:
                show(cid, mid, wait)
            else:
                mid = (say(cid, wait).get('result') or {}).get('message_id')
            pages = series._pages(region, first, 2)
            with HALF_LOCK:
                for sym, p in zip(first, pages):
                    if p and p.get('ok'):
                        cache[sym] = chance.half_note(p, cand[sym])
                half_save()
            log('HALF', region, 'кандидатов %d, прочитано %d, в фон %d, %.1f с'
                % (len(cand), len(first), len(rest), time.time() - t0))
        if rest and not HALF_JOB.get(region):
            HALF_JOB[region] = True
            threading.Thread(target=half_bg, args=(region, rest, cand), daemon=True).start()
    with HALF_LOCK:
        items = chance.half_items(cache, now())
        left = sum(1 for s in cand if s not in cache)
    pages = chance.half_pages(region, items, free, at, left)
    page = max(0, min(page, len(pages) - 1))
    show(cid, mid, pages[page], nice_kb(region, 'half', page, len(pages)))


# ---------- брони, которые могут сгореть (/bron) ----------

BRON = {}           # регион -> {номер: срок оплаты со страницы}: страницы читаем только новым броням
BRON_LIST = {}      # регион -> (когда собран, время для подписи, страницы текста) — для листания
BRON_TTL = 120
BRON_LOCK = threading.Lock()
BRON_WORDS = {'брони', 'бронь'}


def cmd_bron(cid, region, page=0, mid=None, fresh=False):
    """/bron — неоплаченные брони региона по сроку оплаты. mid — сообщение, в котором листаем."""
    old = lambda: region not in BRON_LIST or time.time() - BRON_LIST[region][0] > (10 if fresh else BRON_TTL)
    if old():
        if region not in BRON:
            wait = '⏳ Брони: читаю сроки оплаты, первый раз это до минуты…'
            if mid:
                show(cid, mid, wait)
            else:
                mid = (say(cid, wait).get('result') or {}).get('message_id')
        try:
            with BRON_LOCK:
                if old():
                    t0 = time.time()
                    rows, n = chance.bookings(region, BRON.setdefault(region, {}), now())
                    at = now()
                    BRON_LIST[region] = (time.time(), at, chance.bron_pages(region, rows, at))
                    log('BRON', region, '%d броней, страниц %d, %.1f с' % (len(rows), n, time.time() - t0))
        except Exception as e:
            log('bron', region, e)
            return show(cid, mid, fail_text())
    _, at, pages = BRON_LIST[region]
    page = max(0, min(page, len(pages) - 1))
    to = lambda n, text: {'text': text, 'callback_data': 'j|%s|%d' % (region, n)}
    kb = [([to(page - 1, '◂ стр. %d' % page)] if page else []) + ([to(page + 1, 'стр. %d из %d ▸' % (page + 2, len(pages)))]
                                                              if page + 1 < len(pages) else [])]
    kb = [r for r in kb if r] + [[{'text': '🔄 Обновить', 'callback_data': 'J|' + region}]]
    show(cid, mid, pages[page], kb)


# ---------- похожие свободные (кнопка под карточкой) и подбор по дате или имени (/pick) ----------

SIMILAR_MAX = 20    # номеров в группе «похожих»; остальные — ссылкой на весь список
PICK_MAX = 6        # номеров на вариант в подборе


def by_beauty(items):
    """{sym: цена} -> [(sym, цена)]: от самых красивых, при равной красоте — дешевле. Запрещённые буквы — прочь."""
    return sorted(((s, p) for s, p in items.items() if s[3:] not in nice.BLOCKED),
                  key=lambda kv: (-nice.rate(kv[0])[0], kv[1], kv[0]))


def cmd_similar(cid, region, sym):
    """Похожие свободные: те же буквы с другими цифрами и те же цифры с другими буквами — два списка портала."""
    digits, letters = sym[:3], sym[3:]
    with ThreadPoolExecutor(2) as ex:
        fl = ex.submit(srs.carry(srs.fetch_free), region, '', letters)
        fd = ex.submit(srs.carry(srs.fetch_free), region, digits)
        try:
            by_l, by_d = fl.result(), fd.result()
        except Exception as e:
            log('similar', region, sym, e)
            return say(cid, fail_text())

    def block(title, items, key, note):    # note — чем хорош номер, кроме общего: у одних букв — цифры, и наоборот
        rows = by_beauty({s: p for s, p in items.items() if s != sym})
        if not rows:
            return ['', '<b>%s</b> — свободных нет.' % title]
        out = ['', '<b>%s</b> — %d:' % (title, len(rows))]
        for s, p in rows[:SIMILAR_MAX]:
            n = note(s)
            out.append('%s — %s%s' % (card.pcmd(region, s), card.money(p), ' · ' + html.escape(n) if n else ''))
        if len(rows) > SIMILAR_MAX:
            out.append('… и ещё %d — все: %s' % (len(rows) - SIMILAR_MAX, card.scmd(region, key)))
        return out
    lines = ['🔍 <b>Похожие на %s KG %s %s</b> — свободны без аукциона, цена в сомах' % (region, digits, letters)]
    lines += (block('Те же буквы %s' % letters, by_l, letters, lambda s: nice.digits(s[:3])[1]) +
              block('Те же цифры %s' % digits, by_d, digits, lambda s: nice.letters(s[3:])[1]))
    lines += ['', 'Нажми на номер — пришлю карточку.']
    for page in paginate('\n'.join(lines)):
        say(cid, page)


DATE_IN = re.compile(r'(?<!\d)(\d{1,2})[./\-](\d{1,2})(?:[./\-](\d{4}|\d{2}))?(?!\d)')
PICK_HELP = ('🎯 Подберу свободные номера по дате или имени:\n'
             '<code>/pick 07.03.1995</code> — цифры 703, 073, 070, 995…\n'
             '<code>/pick Тимур</code> — буквы TIM, TMR, TUR\n'
             '<code>/pick Тимур 07.03</code> — и то и другое, а сверху — номера, где совпало всё\n'
             '<code>/pick Айбек 777</code> — свои цифры тоже можно.\nИщу в регионе по умолчанию — сменить: /region.')


def pick_digits(text):
    """Дата -> цифры: 07.03.1995 -> 703, 073, 070, 995, 199; и любые три цифры отдельно.
    -> (варианты, текст без даты и цифр)."""
    out = []
    add = lambda x: out.append(x) if len(x) == 3 and x != '000' and x not in out else None
    m = DATE_IN.search(text)
    if m and 1 <= int(m.group(1)) <= 31 and 1 <= int(m.group(2)) <= 12:
        d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3) or ''
        if len(y) == 2:
            y = ('19' if int(y) > now().year % 100 else '20') + y
        dd, mm = '%02d' % d, '%02d' % mo
        for x in (str(d) + mm, dd + str(mo), str(d) + str(mo), (dd + mm)[:3], (dd + mm)[1:], y[1:], y[:3]):
            add(x)
        text = text[:m.start()] + ' ' + text[m.end():]
    for x in re.findall(r'(?<!\d)\d{3}(?!\d)', text):
        add(x)
    return out[:7], re.sub(r'\d+', ' ', text)


def pick_letters(text):
    """Имя -> буквы: Тимур -> TIM, TMR, TUR; два слова — ещё первая буква и две следующего, три — инициалы."""
    words = [w for w in (re.sub('[^A-Z]', '', translit(w)) for w in re.findall(r'[^\W\d_]+', text)) if w]
    out = []
    add = lambda x: out.append(x) if len(x) == 3 and x not in out and x not in nice.BLOCKED else None
    if words:
        w = words[0]
        add(w[:3])
        add((w[0] + re.sub('[AEIOUY]', '', w[1:]))[:3])
        if len(w) > 3:
            add(w[0] + w[-2:])
        if len(words) > 1:
            add(w[0] + words[1][:2])
            add(''.join(x[0] for x in words[:3]))
    return out[:5]


def cmd_pick(cid, region, arg):
    """/pick 07.03.1995 Тимур — свободные номера с цифрами из даты и буквами из имени: по списку портала на вариант."""
    digs, rest = pick_digits(arg)
    lets = pick_letters(rest)
    if not digs and not lets:
        return say(cid, PICK_HELP)
    jobs = [('d', x) for x in digs] + [('l', x) for x in lets]
    wait = say(cid, '🎯 Подбираю: %d списков портала, это секунд пять…' % len(jobs))
    mid = (wait.get('result') or {}).get('message_id')

    def one(job):
        k, x = job
        try:
            return srs.fetch_free(region, x) if k == 'd' else srs.fetch_free(region, '', x)
        except Exception as e:
            log('pick', region, x, e)
            return None
    with ThreadPoolExecutor(2) as ex:
        res = list(ex.map(srs.carry(one), jobs))
    if all(r is None for r in res):
        return show(cid, mid, fail_text())
    every = {}
    for r in res:
        every.update(r or {})
    lines = ['🎯 <b>Подбор</b> для «%s» · %s' % (html.escape(' '.join(arg.split())[:60]), region_title(region))]
    if digs and lets:
        both = by_beauty({s: p for s, p in every.items() if s[:3] in digs and s[3:] in lets})
        lines += ['', '⭐ <b>Совпало всё</b>: ' + (', '.join('%s — %s' % (card.pcmd(region, s), card.money(p))
                                                         for s, p in both[:20]) or
                                               'свободных, где и цифры, и буквы из подбора, сейчас нет.')]
    for title, kd in (('🔢 Цифры', 'd'), ('🔤 Буквы', 'l')):
        part = [(x, r) for (k, x), r in zip(jobs, res) if k == kd]
        if not part:
            continue
        lines += ['', '<b>%s</b>' % title]
        for x, r in part:
            rows = by_beauty(r) if r else []
            if r is None:
                lines.append('%s — портал не ответил' % x)
            elif not rows:
                lines.append('%s — свободных нет' % x)
            else:
                lines.append('%s — %d: %s%s' % (card.scmd(region, x), len(rows), ', '.join(
                    '%s %s' % (card.pcmd(region, s), card.money(p)) for s, p in rows[:PICK_MAX]),
                    ' …' if len(rows) > PICK_MAX else ''))
    lines += ['', 'Свободны без аукциона, цена в сомах. Нажми на номер — карточка, на цифры или буквы — весь список.']
    pages = paginate('\n'.join(lines))
    show(cid, mid, pages[0])
    for page in pages[1:]:
        say(cid, page)


# ---------- тот же номер во всех регионах (/all) ----------

def cmd_all(cid, arg):
    """/all 777KYH — что с номером в каждом из девяти регионов: девять страниц номера."""
    m = re.search(r'(\d{3})\s*([A-Z]{3})', norm(arg))
    if not m:
        return say(cid, 'Напиши номер: <code>/all 777KYH</code> — покажу, что с ним во всех регионах.')
    sym = m.group(1) + m.group(2)
    regions = sorted(srs.REGIONS)

    def one(region):
        try:
            return srs.fetch_plate(region, sym, timeout=15, tries=2)
        except Exception:
            return None

    with ThreadPoolExecutor(3) as ex:
        pages = list(ex.map(srs.carry(one), regions))
    if not any(pages):
        return say(cid, fail_text())
    t, lines = now(), []
    for region, p in zip(regions, pages):
        if p is None:
            lines.append('⚪ %s %s — портал не ответил' % (region, srs.REGIONS[region]))
        elif not p['ok']:
            lines.append('⚪ %s %s — %s' % (region, srs.REGIONS[region], html.escape(p['msg'])))
        else:
            remember(p)
            c = card.build(p, t)
            lines.append('%s %s %s — %s' % (card.EMOJI[c['tone']], card.pcmd(region, sym), srs.REGIONS[region],
                                            html.escape(c['head'])))
    say(cid, '<b>%s %s во всех регионах</b>\n\n%s\n\nНажми номер — карточка с графиком и кнопкой «Следить».'
        % (sym[:3], sym[3:], '\n'.join(lines)))


# ---------- календарь выходов (/soon) и сводки ----------

SOON_FILE = os.path.join(DATA, 'soon.json')
SOON = {}           # регион -> {'upto', 'n': история торгов номеров, 'cal': календарь, 'asked': когда спрашивали}
SOON_LOCK = threading.Lock()        # календарь собирает кто-то один: остальные ждут и берут готовый
SOON_JOB = {'busy': False, 'after': 0.0}
SOON_WORDS = {'скоро', 'календарь', 'что выходит', 'выходят'}
EVE_AT, EVE_PREP, EVE_END, NIGHT_AT, NIGHT_END = (21, 0), (20, 40), (23, 30), (0, 8), (2, 0)


def soon_load():
    try:
        with open(SOON_FILE, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def soon_save():
    """Записать память календаря. Зовётся под SOON_LOCK; верхний уровень копируем — cmd_soon дописывает 'asked'."""
    snap = {r: dict(m) for r, m in list(SOON.items())}
    os.makedirs(DATA, exist_ok=True)
    tmp = SOON_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(snap, f, ensure_ascii=False)
    os.replace(tmp, SOON_FILE)


def soon_age(cal):
    return (now() - dt.datetime.fromisoformat(cal['at'])).total_seconds() if cal else 1e9


def soon_get(region, max_age, on_wait=None):
    """Календарь региона не старше max_age секунд: готовый или собрать. on_wait(первый раз?) — пока собираем."""
    cal = (SOON.get(region) or {}).get('cal')
    if soon_age(cal) <= max_age:
        return cal
    if on_wait:
        upto = (SOON.get(region) or {}).get('upto')
        on_wait(not upto or now() - dt.datetime.fromisoformat(upto) > dt.timedelta(days=soon.BACK - 0.5))
    with SOON_LOCK:
        cal = (SOON.get(region) or {}).get('cal')
        if soon_age(cal) <= max_age:
            return cal
        t0 = time.time()
        cal = soon.build(region, now(), SOON)
        SOON[region]['cal'] = cal
        soon_save()
        log('SOON', region, 'выходят %d, открыто страниц %d, торгов %d + %d, %.0f с' % (
            len(cal['items']), cal['read'], cal['failed'], cal['planned'], time.time() - t0))
        return cal


def soon_kb(cid, region, n, total):
    turn = lambda to, text: {'text': text, 'callback_data': 'k|%s|%d' % (region, to)}
    rows = []
    if total > 1:
        rows.append(([turn(n - 1, '◂ стр. %d' % n)] if n else [])
                    + ([turn(n + 1, 'стр. %d из %d ▸' % (n + 2, total))] if n + 1 < total else []))
    sub = S.chat(cid).get('soon') == region
    rows.append([{'text': '🔕 Не присылать по вечерам' if sub else '🌙 Присылать каждый вечер',
                  'callback_data': 'd|%s|%d' % (region, n)},
                 {'text': '🔄 Обновить', 'callback_data': 'K|' + region}])
    return rows


def cmd_soon(cid, region, page=0, mid=None, fresh=False):
    """Календарь выходов региона. mid — сообщение, в котором листаем или обновляем."""
    with S.lock:
        SOON.setdefault(region, {})['asked'] = now().isoformat()

    def wait(first):
        nonlocal mid
        text = ('🔎 Календарь выходов %s: читаю торги за неделю и страницы номеров. Для региона это первый раз — '
                'до 10 минут, пришлю сюда. Дальше календарь обновляется за минуту-две.' % region if first else
                '🔎 Обновляю календарь выходов %s: торги за неделю, минута-две…' % region)
        if mid:
            show(cid, mid, text)
        else:
            mid = (say(cid, text).get('result') or {}).get('message_id')

    try:
        cal = soon_get(region, 1800 if fresh else 6 * 3600, wait)
    except Exception as e:
        log('soon', region, e)
        return show(cid, mid, fail_text())
    pages = paginate(soon.fmt(region, cal, now()))
    page = max(0, min(page, len(pages) - 1))
    show(cid, mid, pages[page], soon_kb(cid, region, page, len(pages)))


def soon_sub(cid, region, page, mid):
    with S.lock:
        ch = S.chat(cid)
        on = ch.get('soon') != region
        if on:
            ch['soon'] = region
        else:
            ch.pop('soon', None)
        S.touch()
    if on:
        say(cid, '🌙 Каждый вечер в 21:00 пришлю, какие номера %s выходят без аукциона этой ночью, а после 00:00 — '
                 'что из них вышло и что уже забронировали. Отключить — та же кнопка в /soon.' % region_title(region))
    cmd_soon(cid, region, page, mid)


def soon_regions():
    with S.lock:
        return sorted({ch['soon'] for ch in S.d['chats'].values() if ch.get('soon')})


def subscribers(region):
    with S.lock:
        return [int(k) for k, ch in S.d['chats'].items() if ch.get('soon') == region]


def soon_evening(region):
    """Вечер: собрать календарь, проверить по страницам, что выходит этой ночью, и в 21:00 разослать."""
    cal = soon_get(region, 3600)
    t = now()
    syms = soon.tonight(region, cal, t)
    day = t.date().isoformat()
    with S.lock:
        S.d.setdefault('tonight', {})[region] = {'date': (t.date() + dt.timedelta(days=1)).isoformat(), 'syms': syms}
        S.touch()
    at = dt.datetime.combine(t.date(), dt.time(*EVE_AT))
    while now() < at:
        time.sleep(5)
    text = soon.evening(region, syms, cal, now())
    with S.lock:
        S.d.setdefault('soon_sent', {})['eve|' + region] = day
        S.touch()
    chats = subscribers(region)
    for cid in chats:
        say(cid, text, [[{'text': '⏳ Весь календарь', 'callback_data': 'o|' + region}]])
    log('SOON вечер', region, 'выходят %d, чатов %d' % (len(syms), len(chats)))


def soon_night(region):
    """После полуночи: что из вечерней сводки вышло, забронировано, осталось на аукционе."""
    with S.lock:
        info = dict((S.d.get('tonight') or {}).get(region) or {})
    text = soon.night_report(region, info.get('syms') or {}, now()) if info.get('syms') else None
    with S.lock:
        S.d.setdefault('soon_sent', {})['night|' + region] = now().date().isoformat()
        S.touch()
    chats = subscribers(region) if text else []
    for cid in chats:
        say(cid, text)
    log('SOON ночь', region, 'номеров %d, чатов %d' % (len(info.get('syms') or {}), len(chats)))


def soon_job(fn, region):
    try:
        fn(region)
    except Exception as e:
        SOON_JOB['after'] = time.time() + 600       # портал лежит — не долбим его каждую секунду
        log('soon job', fn.__name__, region, e if isinstance(e, RuntimeError) else traceback.format_exc())
    finally:
        SOON_JOB['busy'] = False


def soon_tick(t, pool):
    """Раз в секунду из цикла слежения: пора ли вечерней сводке, ночному отчёту или обновить календарь."""
    if SOON_JOB['busy'] or time.time() < SOON_JOB['after']:
        return
    hm = (t.hour, t.minute)
    today = t.date().isoformat()
    sent = S.d.get('soon_sent') or {}
    regs = soon_regions()
    job = None
    if EVE_PREP <= hm < EVE_END:
        job = next(((soon_evening, r) for r in regs if sent.get('eve|' + r) != today), None)
        if not job:         # календари, которые спрашивали за две недели, держим свежими: иначе история устареет
            old = (t - dt.timedelta(days=14)).isoformat()
            job = next(((lambda r: soon_get(r, 3600), r) for r, m in sorted(SOON.items())
                        if r not in regs and m.get('asked', '') > old
                        and (m.get('cal') or {}).get('at', '') < today), None)
    elif NIGHT_AT <= hm < NIGHT_END:
        night = S.d.get('tonight') or {}
        job = next(((soon_night, r) for r in regs
                    if sent.get('night|' + r) != today and (night.get(r) or {}).get('date') == today), None)
    if job:
        SOON_JOB['busy'] = True
        pool.submit(srs.carry(soon_job), *job)


def send_nice_soon(cid, region, page, mid):
    """Подборка «Скоро выйдут»: красивые из календаря выходов. Сам календарь здесь не собираем — это /soon."""
    cal = (SOON.get(region) or {}).get('cal')
    if not cal:
        text = ('<b>%s</b> · %s\n\nКалендарь выходов для региона ещё не собран. Открой /soon%s — первый раз это до '
                '10 минут, потом красивые из него появятся здесь.'
                % (nice.CATS['soon'][0], region_title(region), '' if region == DEFAULT_REGION else ' ' + region[1]))
        return show(cid, mid, text, nice_kb(region, 'soon', 0, 1))
    items = soon.upcoming(cal, now())
    pages = nice.pages(region, 'soon', {x['sym']: x['np'] for x in items}, dt.datetime.fromisoformat(cal['at']),
                       {x['sym']: dt.date.fromisoformat(x['rel']) for x in items})
    page = max(0, min(page, len(pages) - 1))
    show(cid, mid, pages[page], nice_kb(region, 'soon', page, len(pages)))


def show_plates(cid, plates):
    for region, sym in plates:
        p, c = send_card(cid, region, sym)
        if p and watching(cid, region, sym):
            with S.lock:
                e = S.d['watch'].get(wkey(region, sym))
                if e:
                    refresh_entry(e, p, c)


def on_message(m):
    cid = m['chat']['id']
    text = (m.get('text') or '').strip()
    if not text:
        return
    if banned(cid):
        return log('BANNED', cid, '|', ' '.join(text.split())[:100])
    note(cid, m.get('from') or m['chat'], text=text)
    region = region_of(cid)
    cmd, _, arg = text.partition(' ')
    cmd = cmd.split('@')[0].lower()
    if NAME_WAIT.pop(cid, 0) > time.time() - 600 and not cmd.startswith('/'):
        return send_name(cid, region, text)
    if cmd == '/stats' and cid == ADMIN:
        return cmd_stats(cid)
    if cmd in ('/ban', '/unban') and cid == ADMIN:
        return cmd_ban(cid, arg, cmd == '/ban')
    if cmd == '/backup' and cid == ADMIN:
        return send_backup(cid)
    if cmd.startswith('/') and cmd not in CMDS:
        # быстрый доступ: /777EEF и /02_777EEF — карточка, /EEF и /02_EEF — вся серия, /777 и /02_777 — все с цифрами
        q = cmd[1:].upper()
        mm = re.fullmatch(r'(?:(0[1-9])_)?(\d{3}[A-Z]{3})', q)
        if mm:
            return show_plates(cid, [(mm.group(1) or DEFAULT_REGION, mm.group(2))])
        mm = re.fullmatch(r'(?:(0[1-9])_)?(%s)' % LIST_KEY, q)
        if mm:
            return send_list(cid, mm.group(1) or DEFAULT_REGION, mm.group(2))
        return say(cid, HELP % region_title(region))
    if cmd in ('/start', '/help'):
        mm = re.fullmatch(r'(0[1-9])_(\d{3}[A-Z]{3})', arg.strip().upper())
        if cmd == '/start' and mm:      # пришёл по ссылке «Поделиться»: t.me/бот?start=01_777KYH — сразу карточка
            show_plates(cid, [(mm.group(1), mm.group(2))])
        else:
            say(cid, HELP % region_title(region))
        if cmd == '/start' and 'region' not in S.chat(cid):     # первый запуск — один раз спрашиваем регион
            cmd_region(cid, intro='Для начала выбери регион — в нём буду искать, когда регион не указан. '
                                  'Сменить потом: /region')
        return
    if cmd == '/region':
        return cmd_region(cid, arg)
    if cmd == '/list':
        return cmd_list(cid)
    if cmd == '/sub':
        return cmd_sub(cid, arg)
    if cmd == '/blat':
        mm = re.fullmatch(r'0?([1-9])', arg.strip())
        return send_nice(cid, '0' + mm.group(1) if mm else region)
    if text.lower() in NICE_WORDS:
        return send_nice(cid, region)
    if cmd in ('/bron', '/half'):
        mm = re.fullmatch(r'0?([1-9])', arg.strip())
        reg = '0' + mm.group(1) if mm else region
        return cmd_bron(cid, reg) if cmd == '/bron' else send_nice(cid, reg, 'half')
    if text.lower() in BRON_WORDS:
        return cmd_bron(cid, region)
    if cmd == '/all':
        return cmd_all(cid, arg)
    if cmd == '/pick':
        return cmd_pick(cid, region, arg)
    if cmd == '/name':
        return cmd_name(cid, region, arg)
    if cmd == '/soon':
        mm = re.fullmatch(r'0?([1-9])', arg.strip())
        return cmd_soon(cid, '0' + mm.group(1) if mm else region)
    if text.lower() in SOON_WORDS:
        return cmd_soon(cid, region)
    if cmd == '/mode':
        ch = S.chat(cid)
        ch['mode'] = 'photo' if ch.get('mode') != 'photo' else 'widget'
        S.touch()
        return say(cid, 'Карточку теперь шлю %s.' % ('картинкой' if ch['mode'] == 'photo' else 'виджетом (где он не поддержан — картинкой или текстом)'))
    plates = find_plates(text, region)
    if plates:
        return show_plates(cid, plates)
    mm = SERIES_IN.fullmatch(norm(text).strip()) or DIGITS_IN.fullmatch(norm(text).strip())
    if mm:
        return send_list(cid, (mm.group(1) or region).zfill(2), mm.group(2))
    name = name_text(text) if text.isascii() and len(text.replace(' ', '')) >= 4 else None
    if name and not name_breaks(name):
        return send_name(cid, region, text)        # LEXUS, VIP 01 — похоже на именной: покажем его
    say(cid, 'Не вижу номера. Пришли номер — <code>888 KYH</code>, три буквы серии — <code>EEF</code> — '
             'или три цифры — <code>777</code>. Именной — <code>/name LEXUS</code>. /help')


def on_callback(q):
    cid = q['message']['chat']['id']
    mid = q['message']['message_id']
    act, _, rest = (q.get('data') or '').partition('|')
    done = lambda text='': tg('answerCallbackQuery', {'callback_query_id': q['id'], 'text': text})
    if banned(cid):
        return log('BANNED', cid, '| кнопка', q.get('data') or '')
    note(cid, q.get('from') or {}, button=q.get('data') or '')
    if act == 'x':
        with S.lock:
            e = S.d['masks'].get(rest)
            if e and cid in e['chats']:
                e['chats'].remove(cid)
                (e.get('cap') or {}).pop(str(cid), None)
                if not e['chats']:
                    del S.d['masks'][rest]
                S.touch()
        done('Маска убрана')
        return cmd_list(cid)
    if act == 'g':      # выбор региона по умолчанию
        ok = re.fullmatch(r'0[1-9]', rest)
        done('Регион %s' % rest if ok else '')
        return set_region(cid, rest, mid) if ok else None
    if act == 'n':      # именной номер: буква O обычная или как ноль — регион|1/0|текст
        mm = re.fullmatch(r'(0[1-9])\|([01])\|(.+)', rest)
        name = name_text(mm.group(3)) if mm else None
        done()
        return send_name(cid, mm.group(1), name, o0=mm.group(2) == '1', mid=mid) if name else None
    if act == 'N':      # именной номер файлом без сжатия: регион|1/0|текст
        mm = re.fullmatch(r'(0[1-9])\|([01])\|(.+)', rest)
        name = name_text(mm.group(3)) if mm else None
        done('Отправляю файл…' if name else '')
        return send_name_file(cid, mm.group(1), name, mm.group(2) == '1') if name else None
    if act == 'v':      # другой вариант именного номера — новым сообщением: регион|текст
        mm = re.fullmatch(r'(0[1-9])\|(.+)', rest)
        name = name_text(mm.group(2)) if mm else None
        done()
        return send_name(cid, mm.group(1), name) if name else None
    if act in ('j', 'J'):   # брони: j — листать, J — перечитать портал
        mm = re.fullmatch(r'(0[1-9])(?:\|(\d{1,3}))?', rest)
        done('Обновляю…' if act == 'J' and mm else '')
        return cmd_bron(cid, mm.group(1), int(mm.group(2) or 0), mid, fresh=act == 'J') if mm else None
    if act == 'p':      # листаем список: регион|буквы или цифры|страница
        mm = re.fullmatch(r'(0[1-9])\|(%s)\|(\d{1,3})' % LIST_KEY, rest)
        done()
        return send_list(cid, mm.group(1), mm.group(2), page=int(mm.group(3)), mid=mid) if mm else None
    if act in ('k', 'K', 'o', 'd'):     # календарь: k — листать, K — обновить, o — открыть новым сообщением, d — сводка
        mm = re.fullmatch(r'(0[1-9])(?:\|(\d{1,3}))?', rest)
        done({'K': 'Обновляю…', 'd': 'Готово'}.get(act, '') if mm else '')
        if not mm:
            return None
        region, page = mm.group(1), int(mm.group(2) or 0)
        if act == 'd':
            return soon_sub(cid, region, page, mid)
        return cmd_soon(cid, region, page, None if act == 'o' else mid, fresh=act == 'K')
    if act in ('b', 'f'):       # красивые номера: регион|подборка|страница; f — перечитать портал
        mm = re.fullmatch(r'(0[1-9])\|(%s)(?:\|(\d{1,3}))?' % '|'.join(nice.CATS), rest)
        done('Обновляю…' if act == 'f' else '')
        return send_nice(cid, mm.group(1), mm.group(2), int(mm.group(3) or 0), mid, act == 'f') if mm else None
    region, _, sym = rest.partition('|')
    if act in ('m', 's') and re.fullmatch(r'0[1-9]', region) and re.fullmatch(LIST_KEY, sym):
        if act == 'm':
            done('Подписываю')
            return cmd_sub(cid, '%s %s' % (region, sym))
        done('Обновляю…')
        return send_list(cid, region, sym, fresh=True)
    if not re.fullmatch(r'0[1-9]', region) or not re.fullmatch(r'\d{3}[A-Z]{3}', sym):
        return done()
    if act == 'u':
        drop_watch(cid, region, sym)
        done('Больше не слежу')
        p = srs.fetch_plate(region, sym)
        if p['ok']:
            tg('editMessageReplyMarkup', {'chat_id': cid, 'message_id': mid,
                                          'reply_markup': {'inline_keyboard': keyboard(card.build(p, now()), cid)}})
        return
    if act == 'w':
        p = srs.fetch_plate(region, sym)
        if not p['ok']:
            return done('Портал не показал номер')
        c = card.build(p, now())
        if c['state'] in ('sold', 'unknown'):
            return done('За этим номером следить незачем')
        err = add_watch(cid, region, sym, p, c)
        if err:
            return done(err)
        done('Слежу')
        tg('editMessageReplyMarkup', {'chat_id': cid, 'message_id': mid, 'reply_markup': {'inline_keyboard': keyboard(c, cid)}})
        return say(cid, watch_note(c))
    if act in ('r', 'c'):
        done('Обновляю…' if act == 'r' else '')
        return show_plates(cid, [(region, sym)])
    if act == 'a':
        done()
        return cmd_all(cid, sym)
    if act == 'h':
        done()
        return cmd_similar(cid, region, sym)
    done()


def main():
    if not TOKEN:
        sys.exit('нет BOT_TOKEN (окружение или .env)')
    plate_font()
    if len(sys.argv) > 2 and sys.argv[1] == 'card':
        cid = int(sys.argv[2])
        for region, sym in find_plates(' '.join(sys.argv[3:])):
            p, c = send_card(cid, region, sym)
            print(region, sym, 'ok' if p else 'не отправлено')
        return
    me = tg('getMe')
    if not me.get('ok'):
        sys.exit('getMe: %s' % me.get('description'))
    SOON.update(soon_load())
    BOT_USER[0], STARTED[0] = me['result']['username'], now().strftime('%d.%m %H:%M')
    log('бот @%s, номеров под слежением %d, масок %d' % (me['result']['username'], len(S.d['watch']), len(S.d['masks'])))
    try:
        t0 = time.time()
        ok = srs.fetch_plate('01', '777AAA', timeout=15, tries=2)['ok']
        log('портал отвечает: %s, %d мс' % ('да' if ok else 'страница не разобрана', (time.time() - t0) * 1000))
    except Exception as e:
        log('ПОРТАЛ НЕ ОТВЕЧАЕТ отсюда:', e)
    tg('setMyCommands', {'commands': [
        {'command': 'soon', 'description': 'Скоро без аукциона'},
        {'command': 'blat', 'description': 'Красивые номера'},
        {'command': 'half', 'description': 'Скоро подешевеют вдвое'},
        {'command': 'bron', 'description': 'Брони, которые могут сгореть'},
        {'command': 'pick', 'description': 'Подбор по дате или имени: /pick Тимур 07.03'},
        {'command': 'all', 'description': 'Номер во всех регионах: /all 777KYH'},
        {'command': 'name', 'description': 'Именной номер: /name LEXUS'},
        {'command': 'list', 'description': 'За чем слежу'},
        {'command': 'sub', 'description': 'Маска: /sub 777, /sub HAH, /sub 777 до 30000'},
        {'command': 'region', 'description': 'Регион по умолчанию'},
        {'command': 'mode', 'description': 'Виджет или картинка'},
        {'command': 'help', 'description': 'Как пользоваться'}]})
    threading.Thread(target=watcher, daemon=True).start()
    # Восемь обработчиков: пока четверо ждут длинные списки, остальным листание из памяти и карточки не ждут
    # в очереди. Портал от этого чаще не спрашивается — его держит очередь srs._throttle.
    pool = ThreadPoolExecutor(8)

    def handle(u):
        try:
            if 'message' in u:
                on_message(u['message'])
            elif 'callback_query' in u:
                on_callback(u['callback_query'])
        except Exception:
            log('update', traceback.format_exc())
            bump('err')

    while True:
        r = tg('getUpdates', {'offset': S.d.get('offset', 0), 'timeout': 50,
                              'allowed_updates': ['message', 'callback_query']}, timeout=70)
        if not r.get('ok'):
            log('getUpdates', r.get('description'))
            time.sleep(3)
            continue
        for u in r['result']:
            S.d['offset'] = u['update_id'] + 1
            S.touch()
            pool.submit(handle, u)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        S.save(force=True)
