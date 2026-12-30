# -*- coding: utf-8 -*-
"""Bot Telegram cá nhân theo dõi điểm cuối kỳ IUH, HK1 2026-2027.
Python 3.10+; pip install pyTelegramBotAPI httpx lxml playwright
Cài Chromium: python -m playwright install chromium
Chạy: python bot_diem_iuh.py (điền các biến cấu hình ở đầu file hoặc dùng biến môi trường).
Kiểm thử bộ đọc: python bot_diem_iuh.py --test
"""
from html import escape
import getpass
import os
import io
import queue
import threading
import re
import sqlite3
import sys
import time
import unicodedata
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import html

# ==================== CẤU HÌNH BOT ====================
TOKEN = '7607703878:AAE9p5nA2MuO-fljJVnIvXa-DZIZgkh5Svc'       # Token bot từ BotFather
ID = 6764044761           # Telegram ID cá nhân (số nguyên)
MSSV = '25641051'        # Mã sinh viên IUH (tùy chọn)
PASSWORD = 'Dang=2007'    # Mật khẩu IUH (tùy chọn, để trống nếu muốn nhập an toàn ở terminal)
# Không chia sẻ file sau khi đã điền token hoặc mật khẩu.
# Biến môi trường sẽ được ưu tiên nếu đã cấu hình.
# =====================================================

BASE = 'https://sv.iuh.edu.vn'
LOGIN = BASE + '/sinh-vien-dang-nhap.html'
GRADE_URL = BASE + '/ket-qua-hoc-tap.html'
TERM = 'HK1 2026-2027'
INTERVAL = max(10, int(os.getenv('CHECK_INTERVAL', '10')))
DB = os.getenv('IUH_DB', 'diem_iuh_hk1_2026_2027.sqlite3')


def norm(s):
    s = unicodedata.normalize('NFD', s.lower().replace('đ', 'd'))
    return ' '.join(''.join(c for c in s if unicodedata.category(c) != 'Mn').split())


def txt(node):
    return ' '.join(node.text_content().split()) if node is not None else ''


def semester(text):
    """Nhận diện nhãn HK; trả True cho kỳ đích, False cho kỳ khác, None nếu không phải nhãn."""
    s = norm(text)
    years = re.search(r'(?<!\d)(20\d{2})\s*[-–—/]\s*(20\d{2})(?!\d)', s)
    if not years:
        return None
    k = re.search(r'\b(?:hoc\s*ky|hk|ky)\s*[:.]?\s*([123])\b', s)
    if not k:
        k = re.match(r'^\s*([123])\s*[-:( ]', s)
    if not k:
        return None
    return k.group(1) == '1' and years.groups() == ('2026', '2027')


def cells(row):
    return row.xpath('./th|./td')


def expand(rows):
    """Mở rộng rowspan, colspan thành lưới cột thật; giữ nguyên node để nhận diện hàng gộp."""
    active = {}
    result = []
    for row in rows:
        grid = {i: node for i, (node, end) in active.items() if end > 0}
        active = {i: (node, end - 1) for i, (node, end) in active.items() if end > 1}
        pos = 0
        for cell in cells(row):
            while pos in grid:
                pos += 1
            width = max(1, int(cell.get('colspan', '1')))
            height = max(1, int(cell.get('rowspan', '1')))
            for j in range(pos, pos + width):
                grid[j] = cell
                if height > 1:
                    active[j] = (cell, height - 1)
            pos += width
        result.append(grid)
    return result


def grade_value(value):
    s = value.strip().replace(',', '.')
    if re.fullmatch(r'\d{1,2}(?:\.\d+)?', s) and 0 <= float(s) <= 10:
        return value.strip()
    return None


class PortalError(Exception):
    pass


class SessionExpired(PortalError):
    pass


class PausePortal(PortalError):
    pass


def parse_grades(page):
    """Bộ đọc theo HTML IUH quan sát ngày 20/12/2026."""
    root = html.fromstring(page)
    tables = root.xpath('//table[@id="xemDiem_aaa"]')
    if len(tables) != 1:
        raise PortalError('Không tìm thấy bảng điểm IUH xemDiem_aaa.')
    table = tables[0]
    header_rows = table.xpath('./thead/tr')
    if not header_rows:
        raise PortalError('Không tìm thấy tiêu đề bảng điểm IUH.')
    header = expand(header_rows)[0]
    expected = {1: 'ma lop hoc phan', 2: 'ten mon hoc/hoc phan', 19: 'cuoi ky', 20: 'diem tong ket', 23: 'xep loai'}
    if any(i not in header or norm(txt(header[i])) != label for i, label in expected.items()):
        raise PortalError('Cấu trúc cột IUH thay đổi; tạm dừng để tránh báo sai.')
    out = {}
    matched = False
    active = False
    for row in table.xpath('./tbody/tr|./tr'):
        heads = row.xpath('./td[contains(concat(" ", normalize-space(@class), " "), " row-head ")]')
        if heads:
            # Bất kỳ tiêu đề học kỳ nào khác đều chấm dứt phạm vi theo dõi.
            label = norm(txt(heads[0]))
            active = bool(re.fullmatch(r'hk\s*1\s*\(\s*2026\s*[-–—/]\s*2027\s*\)', label))
            matched |= active
            continue
        if not active:
            continue
        tds = cells(row)
        finals = row.xpath('./td[@title="DiemThi"]')
        if not finals:
            # Bỏ qua hàng tổng kết, nhưng nếu là hàng môn học thì dừng an toàn.
            if len(tds) >= 4 and re.fullmatch(r'\d+', txt(tds[0])):
                raise PortalError('Hàng môn học không có ô DiemThi; đã dừng để tránh báo sai.')
            continue
        if len(finals) != 1 or len(tds) != 27 or finals[0] != tds[19]:
            raise PortalError('Cấu trúc ô DiemThi thay đổi; đã dừng để tránh báo sai.')
        code, name = txt(tds[1]), txt(tds[2])
        if not re.fullmatch(r'\d+', txt(tds[0])) or not re.fullmatch(r'\w[\w.-]{1,49}', code) or not name:
            raise PortalError('Không nhận diện được mã lớp hoặc tên môn.')
        value = grade_value(txt(finals[0]))
        key = code + '|' + norm(name)
        if key in out:
            raise PortalError('Trùng mã lớp/tên môn trong học kỳ đích; đã dừng.')
        out[key] = (code, name, value, txt(tds[20]), txt(tds[23]))
    if not matched or not out:
        raise PortalError('Không tìm thấy môn học của HK1 (2026 - 2027).')
    return out


def safe_url(base, target):
    url = urljoin(base, target)
    p = urlsplit(url)
    if p.scheme != 'https' or p.hostname != 'sv.iuh.edu.vn' or p.port not in (None,443) or p.username or p.password:
        raise PortalError('Địa chỉ ngoài cổng IUH; đã dừng để bảo vệ phiên đăng nhập.')
    return url


class IUH:
    login_form = 'form:has(input[name="Password"][type="password"]):has(input[name="Captcha"])'
    errors = '.validation-summary-errors,.field-validation-error,.alert-danger,.toast-error,.swal2-html-container,[role="alert"]'

    def __init__(self, username, password):
        self.username, self.password = username, password
        self.engine = self.browser = self.page = None
        self.form = self.grade_url = None
        self.dialog = ''

    def close(self):
        try:
            if self.browser:
                self.browser.close()
        finally:
            if self.engine:
                self.engine.stop()
            self.engine = self.browser = self.page = self.form = self.grade_url = None

    def on_dialog(self, dialog):
        self.dialog = dialog.message
        dialog.dismiss()

    def new_captcha(self):
        from playwright.sync_api import sync_playwright, Error
        self.close()
        try:
            self.engine = sync_playwright().start()
            self.browser = self.engine.chromium.launch()
            self.page = self.browser.new_page()
            self.page.on('dialog', self.on_dialog)
            response = self.page.goto(LOGIN, wait_until='domcontentloaded')
            if response and response.status >= 400:
                raise PortalError(f'IUH trả HTTP {response.status} khi mở đăng nhập.')
            safe_url(BASE, self.page.url)
            self.form = self.page.locator(self.login_form)
            self.form.wait_for(state='visible', timeout=15000)
            self.form.locator('[name="UserName"]').fill(self.username)
            self.form.locator('[name="Password"]').fill(self.password)
            image = self.form.locator('img#newcaptcha')
            self.page.wait_for_function("""s => {
                const img=document.querySelector(s);
                return img && img.complete && img.naturalWidth > 0;
            }""", arg='form:has(input[name="Password"]) img#newcaptcha', timeout=15000)
            return image.screenshot()
        except Error as exc:
            reason = 'Chạy python -m playwright install chromium.' if not self.browser else 'Không tải được form hoặc ảnh CAPTCHA trong trình duyệt.'
            raise PortalError(reason) from exc

    def login(self, captcha):
        from playwright.sync_api import Error
        form, self.form = self.form, None
        self.dialog = ''
        try:
            safe_url(BASE, self.page.url)
            action = safe_url(self.page.url, form.get_attribute('action') or self.page.url)
            if urlsplit(action).path != urlsplit(LOGIN).path:
                raise PortalError('Địa chỉ gửi form sinh viên đã thay đổi.')
            form.locator('[name="Captcha"]').fill(captcha)
            form.locator('[type="submit"]').click()
            deadline = time.monotonic() + 12
            while True:
                safe_url(BASE, self.page.url)
                detail = self.dialog
                for element in self.page.locator(self.errors).all():
                    if element.is_visible():
                        detail = detail or element.inner_text().strip()
                if detail:
                    for secret in (self.password, self.username):
                        if secret:
                            detail = detail.replace(str(secret), '…')
                    raise PortalError('IUH thông báo: ' + ' '.join(detail.split())[:200] + ' Gửi /start để thử lại.')
                if not form.is_visible() or time.monotonic() >= deadline:
                    break
                self.page.wait_for_timeout(250)
        except Error as exc:
            raise PortalError('Không hoàn tất được thao tác gửi form IUH. Gửi /start để thử lại.') from exc
        self.grade_url = GRADE_URL

    def grades(self):
        from playwright.sync_api import Error
        # Dùng cookie của chính trình duyệt vừa đăng nhập cho một GET mỗi lượt.
        try:
            response = self.page.context.request.get(self.grade_url, max_redirects=0, timeout=20000)
            try:
                status = response.status
                if status == 401 or (300 <= status < 400 and
                        urlsplit(urljoin(self.grade_url, response.headers.get('location',''))).path == urlsplit(LOGIN).path):
                    raise SessionExpired('IUH yêu cầu đăng nhập lại.')
                if status >= 300:
                    raise PortalError(f'Bảng điểm trả HTTP {status}.')
                content = response.text()
            finally:
                response.dispose()
        except Error as exc:
            raise PortalError('Không tải được trang điểm từ phiên trình duyệt.') from exc
        if html.fromstring(content).xpath('//form[.//input[@name="Password"] and .//input[@name="Captcha"]]'):
            raise SessionExpired('Trang bảng điểm trả về form đăng nhập.')
        return parse_grades(content)


class TelegramError(RuntimeError):
    pass


class GradeNotice(str):
    """Chỉ thông báo điểm mới sử dụng HTML Telegram."""


def send_message(bot, owner, message):
    try:
        if isinstance(message, GradeNotice):
            bot.send_message(owner, message, parse_mode='HTML')
        else:
            bot.send_message(owner, message)
    except Exception:
        # Không in exception gốc vì URL có thể chứa token Telegram.
        raise TelegramError('Không gửi được tin nhắn Telegram.') from None


def send_captcha(bot, owner, image):
    photo = io.BytesIO(image)
    photo.name = 'captcha.png'
    try:
        bot.send_photo(owner, photo, caption='🔐 CAPTCHA IUH\nTrả lời bằng mã trong ảnh.')
    except Exception:
        raise TelegramError('Không gửi được ảnh CAPTCHA qua Telegram.') from None


class Store:
    def __init__(self, db):
        self.db = sqlite3.connect(db)
        self.db.execute('CREATE TABLE IF NOT EXISTS grades (course TEXT PRIMARY KEY, grade TEXT)')
        self.db.commit()

    def update(self, grades, notify):
        old = dict(self.db.execute('SELECT course,grade FROM grades'))
        baseline = not old
        for key, (_code, name, value, total, rank) in grades.items():
            if key in old and old[key] is None and value is not None:
                notify(GradeNotice(
                    f'🔔 <b>{escape(name)}</b> đã có điểm cuối kỳ!\n'
                    '🫣 Chạm để xem kết quả\n\n'
                    f'<tg-spoiler>Điểm cuối kỳ: {escape(value)}\n'
                    f'Điểm tổng kết: {escape(total or "Chưa cập nhật")}\n'
                    f'Xếp loại: {escape(rank or "Chưa cập nhật")}</tg-spoiler>'
                ))
            # Một môn đã thông báo không được reset khi web tạm ẩn điểm.
            if key not in old or (old[key] is None and value is not None):
                self.db.execute('INSERT OR REPLACE INTO grades VALUES (?,?)', (key,value))
                self.db.commit()
        return baseline


def report(grades):
    return '📚 ' + TERM + '\n' + '\n'.join(f'• {name}: {value if value is not None else "Chưa có điểm cuối kỳ"}' for _,name,value,*_ in grades.values())


def monitor_worker(bot, owner, iuh, commands, db_path=DB):
    """Chỉ luồng này được truy cập session IUH và SQLite, không check/song song."""
    db = Store(db_path)
    watching = False
    next_check = 0.0
    last_check = float('-inf')
    errors = 0
    latest = None

    def send(message):
        send_message(bot, owner, message)

    def safe_send(message):
        try:
            send(message)
        except TelegramError:
            print('Không gửi được thông báo Telegram; kiểm tra kết nối.')

    def challenge():
        nonlocal watching
        watching = False
        try:
            send_captcha(bot, owner, iuh.new_captcha())
        except (PortalError, httpx.HTTPError, TelegramError, ValueError, html.etree.LxmlError) as exc:
            iuh.close()
            detail = str(exc) if isinstance(exc, (PortalError, TelegramError)) else type(exc).__name__
            print('Lỗi lấy/gửi CAPTCHA:', detail)
            safe_send('⚠️ ' + detail + '. Gửi /start để thử lại.')

    try:
        challenge()
        while True:
            now = time.monotonic()
            if watching and now >= next_check:
                last_check = now
                try:
                    latest = iuh.grades()
                    first = db.update(latest, send)
                    errors = 0
                    if first:
                        pending = sum(value is None for _, _, value, *_ in latest.values())
                        safe_send(f'✅ Đã lưu trạng thái ban đầu của {len(latest)} môn thuộc {TERM}.\n'
                                  f'Chưa có điểm cuối kỳ: {pending} môn. Các điểm cũ không báo lại.')
                    next_check = time.monotonic() + INTERVAL
                except PortalError as exc:
                    watching = False
                    if isinstance(exc, (PausePortal, SessionExpired)):
                        iuh.close()
                    safe_send('⚠️ ' + str(exc))
                    if isinstance(exc, SessionExpired):
                        challenge()
                except (httpx.HTTPError, TelegramError):
                    errors += 1
                    next_check = time.monotonic() + min(300, INTERVAL * 2 ** min(errors, 5))
                    if errors == 1:
                        safe_send('⚠️ Lỗi mạng/máy chủ tạm thời. Bot sẽ giảm tần suất kiểm tra.')
                except (ValueError, html.etree.LxmlError):
                    watching = False
                    safe_send('⚠️ HTML bảng điểm không hợp lệ; bot đã dừng để tránh báo nhầm.')
            # Không đọc trang liên tục khi chờ lệnh hoặc đang bị lỗi mạng.
            timeout = max(0, next_check - time.monotonic()) if watching else None
            try:
                item = commands.get(timeout=timeout)
            except queue.Empty:
                continue
            if item is None:
                break
            command, argument = item

            try:
                if command in ('/start', '/login'):
                    if watching:
                        safe_send('🟢 Đang theo dõi ' + TERM + '. Gửi /diem để xem điểm.')
                    else:
                        challenge()
                elif command == '/captcha':
                    if not iuh.form:
                        continue
                    if not argument:
                        safe_send('Cú pháp: /captcha MÃ')
                        continue
                    iuh.login(argument)
                    last_check = time.monotonic()
                    latest = iuh.grades()
                    db.update(latest, send)
                    watching = True
                    next_check = max(time.monotonic(), last_check + INTERVAL)
                    errors = 0
                    safe_send(f'✅ Đăng nhập thành công. Đang theo dõi {len(latest)} môn của {TERM}.')
                elif command == '/diem':
                    safe_send(report(latest) if latest else 'Chưa đọc được bảng điểm đúng học kỳ.')
                elif command == '/check':
                    if iuh.grade_url:
                        # Không rút ngắn thời gian chờ do lỗi hoặc giới hạn tần suất.
                        earliest = max(time.monotonic(), last_check + INTERVAL)
                        next_check = max(earliest, next_check) if watching and errors else earliest
                        watching = True
                        safe_send('🔄 Đã xếp lịch kiểm tra (không vượt tần suất đã cấu hình).')
                    else:
                        safe_send('Gửi /start để nhận ảnh.')
                elif command == '/status':
                    status = '🟢 Đang theo dõi' if watching else '⏸ Đã dừng'
                    safe_send(f'{status}\n{TERM}\nChu kỳ: {INTERVAL} giây')
                elif command == '/stop':
                    watching = False
                    iuh.close()
                    safe_send('⏸ Đã dừng và đóng phiên IUH. Gửi /start để theo dõi lại.')
            except PortalError as exc:
                watching = False
                iuh.close()
                if isinstance(exc, SessionExpired):
                    safe_send('⚠️ Sau khi gửi form, IUH vẫn yêu cầu đăng nhập. Chưa xác định được nguyên nhân. Gửi /start để thử lại.')
                else:
                    safe_send('⚠️ ' + str(exc))
            except (httpx.HTTPError, TelegramError, ValueError, html.etree.LxmlError):
                watching = False
                safe_send('⚠️ Không thực hiện được lệnh. Vui lòng thử lại sau.')
    finally:
        iuh.close()
        db.db.close()


def run():
    try:
        import playwright.sync_api
    except ImportError:
        raise SystemExit("Cài trình duyệt cho bot: python -m pip install playwright rồi python -m playwright install chromium")
    import telebot
    token = os.getenv('BOT_TOKEN') or TOKEN or getpass.getpass('Token Telegram bot: ')
    owner = int(os.getenv('OWNER_CHAT_ID') or ID or input('Telegram ID cá nhân: '))
    if owner <= 0 or not token:
        raise SystemExit('Cần token và Telegram ID cá nhân hợp lệ.')
    username = os.getenv('IUH_USERNAME') or MSSV or input('Mã sinh viên IUH: ')
    password = os.getenv('IUH_PASSWORD') or PASSWORD or getpass.getpass('Mật khẩu IUH: ')

    # Phần Telegram sử dụng pyTelegramBotAPI (telebot).
    bot = telebot.TeleBot(token, threaded=False)
    commands = queue.Queue()
    iuh = IUH(username, password)

    started_at = int(time.time())

    def is_owner(message):
        return (message.date >= started_at and message.chat.type == 'private' and message.chat.id == owner
                and message.from_user is not None and message.from_user.id == owner)

    def enqueue(message, command):
        if not is_owner(message):
            return
        parts = (message.text or '').split(maxsplit=1)
        commands.put((command, parts[1].strip() if len(parts) == 2 else ''))

    @bot.message_handler(commands=['start'])
    def start_handler(message):
        enqueue(message, '/start')

    @bot.message_handler(commands=['login'])
    def login_handler(message):
        enqueue(message, '/login')

    @bot.message_handler(commands=['captcha'])
    def captcha_handler(message):
        enqueue(message, '/captcha')

    @bot.message_handler(commands=['diem'])
    def grades_handler(message):
        enqueue(message, '/diem')

    @bot.message_handler(commands=['check'])
    def check_handler(message):
        enqueue(message, '/check')

    @bot.message_handler(commands=['status'])
    def status_handler(message):
        enqueue(message, '/status')

    @bot.message_handler(commands=['stop'])
    def stop_handler(message):
        enqueue(message, '/stop')

    @bot.message_handler(func=lambda m: is_owner(m) and bool(re.fullmatch(r'[A-Za-z0-9]{1,16}', (m.text or '').strip())))
    def captcha_text_handler(message):
        commands.put(('/captcha', message.text.strip()))

    worker = threading.Thread(target=monitor_worker, args=(bot, owner, iuh, commands),
                              name='iuh-monitor', daemon=True)
    worker.start()
    print('Bot đang chạy. Kiểm tra CAPTCHA trong chat riêng Telegram.')
    try:
        bot.infinity_polling(timeout=25, long_polling_timeout=25,
                             allowed_updates=['message'], skip_pending=False)
    finally:
        bot.stop_polling()
        commands.put(None)
        worker.join(timeout=30)


def self_test():
    # IUH có hai form-login trùng ID, nhưng chỉ form sinh viên có Password.
    login_fixture = html.fromstring(
        '<html><form id="form-login" action="/sinh-vien-dang-nhap.html" method="post">'
        '<input name="UserName" id="UserName"><input name="Password" type="password">'
        '<input name="Captcha" id="Captcha"><img id="newcaptcha" src="/WebCommon/GetCaptcha">'
        '</form><form id="form-login" action="/SinhVien/LoginAnonymous" method="post">'
        '<input name="UserName" id="UserName"><input name="Captcha" id="Captcha">'
        '<img id="newcaptcha" src="/WebCommon/GetCaptcha"></form></html>')
    forms = login_fixture.xpath('//form[.//input[@name="UserName"] and .//input[@name="Password" and @type="password"] and .//input[@name="Captcha"]]')
    assert len(forms) == 1 and forms[0].get('action') == '/sinh-vien-dang-nhap.html'
    print('PASS: chọn đúng form đăng nhập sinh viên khi IUH có hai form trùng ID.')
    # Fixture mô phỏng đúng cấu trúc IUH quan sát: 3 hàng tiêu đề, 27 ô,
    # row-head + 26 ô hidden, title DiemThi. Không chứa dữ liệu cá nhân thật.
    header = ('<thead><tr>' + ''.join(f'<th rowspan="3">{x}</th>' for x in
              ('STT','Mã lớp học phần','Tên môn học/học phần','Số tín chỉ','Giữa kỳ')) +
              '<th colspan="9">Thường xuyên</th><th colspan="5">Thực hành</th>' +
              ''.join(f'<th rowspan="3">{x}</th>' for x in
                      ('Cuối kỳ','Điểm tổng kết','Thang điểm 4','Điểm chữ','Xếp loại','Ghi chú','TBQT','Đạt')) +
              '</tr><tr><th colspan="9">LT Hệ số 1</th>'+ '<th rowspan="2">1</th>'*5+
              '</tr><tr>'+'<th>1</th>'*9+'</tr></thead>')
    def term(label):
        return f'<tr><td class="text-start row-head" colspan="27">{label}</td>'+ '<td class="hidden"></td>'*26+'</tr>'
    def course(code, name, grade):
        return '<tr><td>1</td><td>'+code+'</td><td>'+name+'</td><td>3</td>'+ '<td>8</td>'*15+f'<td title="DiemThi">{grade}</td>'+'<td>8,70</td><td>4</td><td>A</td><td>Giỏi</td>'+'<td></td>'*3+'</tr>'
    def page(grade='', target='HK1 (2026 - 2027)'):
        return ('<table id="xemDiem_aaa">'+header+'<tbody>'+term('HK1 (2025 - 2026)')+
                course('OLD','Môn năm cũ','10,00')+term(target)+course('ABC','Môn A',grade)+
                course('DEF','Môn B','0,00')+'<tr><td colspan="27">Điểm trung bình</td></tr>'+
                term('HK2 (2026 - 2027)')+course('XYZ','Môn khác','10,00')+'</tbody></table>')
    first = parse_grades(page())
    assert len(first) == 2 and first['ABC|mon a'][2] is None and first['DEF|mon b'][2] == '0,00'
    store = Store(':memory:')
    notices = []
    assert store.update(first,notices.append) and not notices
    second = parse_grades(page('8,50'))
    store.update(second,notices.append)
    store.update(second,notices.append)
    store.update(first,notices.append)
    store.update(second,notices.append)
    assert len(notices) == 1 and 'Môn A' in notices[0]
    assert isinstance(notices[0], GradeNotice)
    assert notices[0].split('<tg-spoiler>')[1].splitlines() == [
        'Điểm cuối kỳ: 8,50', 'Điểm tổng kết: 8,70', 'Xếp loại: Giỏi</tg-spoiler>']
    for bad in (page(target='HK2 (2026 - 2027)'), page().replace('title="DiemThi"','title="DiemTongKet"')):
        try:
            parse_grades(bad)
        except PortalError:
            pass
        else:
            raise AssertionError('Không được đọc nhầm kỳ hoặc cột điểm')
    print('PASS: đúng cấu trúc IUH, lọc HK1 2026-2027, điểm 0, thông báo mới, chống trùng, chặn sai cột/kỳ.')


if __name__ == '__main__':
    if '--test' in sys.argv:
        self_test()
    else:
        try:
            run()
        except KeyboardInterrupt:
            print('\nĐã dừng bot.')
