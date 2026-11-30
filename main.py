# трекер доходов и расходов на kivy, весь код в одном файле
# что есть в приложении:
# 1. добавление доходов и расходов по категориям, баланс и рентабельность
# 2. графики в реальном времени (matplotlib + kivy garden) на главном экране
# 3. импорт данных из csv и экспорт в csv
# 4. облако (firebase): кнопки "В облако" и "Из облака"
# установка: pip install kivy matplotlib kivy_garden.matplotlib
# запуск: python main.py (не в jupyter)
# для облака в firebase в Rules нужно поставить true для read и write
import csv
import io
import json
import math
import os
import re
import ssl
import threading
import urllib.error
import urllib.request
from datetime import date, datetime
from io import BytesIO

from kivy.app import App
from kivy.clock import Clock
from kivy.core.image import Image as CoreImage
from kivy.core.window import Window
from kivy.lang import Builder
from kivy.properties import NumericProperty, StringProperty
from kivy.storage.jsonstore import JsonStore
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.filechooser import FileChooserListView  # нужен для kv
from kivy.uix.image import Image
from kivy.uix.popup import Popup
from kivy.uix.recycleboxlayout import RecycleBoxLayout  # нужен для kv
from kivy.uix.recycleview import RecycleView  # нужен для kv
from kivy.utils import platform
from matplotlib.figure import Figure

# настройки
FIREBASE_URL = "https://expense-tracker-f4c11-default-rtdb.firebaseio.com"  # адрес моей базы

CATEGORIES = {
    "Расход": ["Аренда", "Зарплата", "Маркетинг", "Закупки", "Транспорт", "Налоги", "Прочее"],
    "Доход": ["Продажи", "Услуги", "Инвестиции", "Возвраты", "Прочее"],
}
MAX_IMPORT_ROWS = 20000
BASE_DIR = os.path.dirname(os.path.abspath(__file__))   # папка где лежит main.py
SAMPLE_FILE = os.path.join(BASE_DIR, "sample_data.csv")   # файл для импорта рядом с main.py

# холст из kivy garden, если не получится то график будет картинкой
try:
    from kivy_garden.matplotlib.backend_kivyagg import FigureCanvasKivyAgg
except Exception:
    FigureCanvasKivyAgg = None

try:
    import certifi   # сертификаты для https, на маке без них бывает ошибка
except ImportError:
    certifi = None


# вспомогательные функции
def money(x):
    # красивая сумма, 1500.5 -> 1 500,50
    return f"{x:,.2f}".replace(",", " ").replace(".", ",")


def parse_amount(text):
    # сумма из текста, 1 500,50 -> 1500.5, только больше нуля
    text = str(text).strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")
    if not re.fullmatch(r"\d{1,12}(\.\d{1,2})?", text):
        raise ValueError("сумма")
    value = round(float(text), 2)
    if value <= 0:
        raise ValueError("сумма")
    return value


def parse_date(text):
    # дата в формате 2026-11-20 или 20.11.2026, пустая строка = сегодня
    text = str(text).strip()
    if not text:
        return date.today().isoformat()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError("дата")


def check(r):
    # проверка записи, нужна для данных из облака и файла
    try:
        amount = r["amount"]
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            return None
        if not math.isfinite(amount) or not 0 < amount < 1e12 or r["type"] not in CATEGORIES:
            return None
        return {
            "type": r["type"],
            "category": str(r["category"])[:50],
            "description": str(r.get("description", ""))[:200],
            "amount": round(float(amount), 2),
            "date": parse_date(r["date"]),
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def csv_safe(text):
    # чтобы excel не принял текст за формулу
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def csv_unsafe(text):
    # обратное действие при импорте
    return text[1:] if text[:1] == "'" and text[1:2] in ("=", "+", "-", "@") else text


def totals(items):
    # доходы, расходы, баланс и рентабельность
    income = sum(i["amount"] for i in items if i["type"] == "Доход")
    expense = sum(i["amount"] for i in items if i["type"] == "Расход")
    balance = income - expense
    margin = f"{balance / income * 100:.1f}%" if income > 0 else "-"   # рентабельность = баланс / доходы
    return income, expense, balance, margin


def firebase_request(method, url, data=None):
    # запрос к firebase, возвращает ответ и текст ошибки
    body = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
    request = urllib.request.Request(url, data=body, method=method,
                                     headers={"Content-Type": "application/json"})
    context = ssl.create_default_context(cafile=certifi.where() if certifi else None)
    try:
        with urllib.request.urlopen(request, timeout=10, context=context) as response:
            text = response.read().decode("utf-8")
        return (json.loads(text) if text.strip() else None), None
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return None, "Доступ запрещён: в Firebase откройте Rules, поставьте true и нажмите Publish"
        if e.code == 404:
            return None, "База не найдена: проверьте FIREBASE_URL"
        return None, f"Ошибка облака, код {e.code}"
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLError):
            return None, "Ошибка SSL-сертификата: выполните pip install --upgrade certifi"
        return None, "Нет соединения с интернетом или неверный адрес базы"
    except (OSError, ValueError):
        return None, "Облако не ответило или вернуло не JSON"


# графики
def to_widget(fig):
    # превращаем график в виджет
    if FigureCanvasKivyAgg is not None:
        try:
            return FigureCanvasKivyAgg(fig)
        except Exception:
            pass
    buf = BytesIO()
    fig.savefig(buf, format="png", dpi=110)
    buf.seek(0)
    return Image(texture=CoreImage(buf, ext="png").texture, fit_mode="contain")


def no_data(ax, title):
    ax.set_title(title, fontsize=11)
    ax.text(0.5, 0.5, "Нет данных", ha="center", va="center", transform=ax.transAxes)
    ax.axis("off")


def pie_figure(by_category, title):
    # круговая диаграмма по категориям
    fig = Figure(figsize=(4, 2.6), layout="tight")
    ax = fig.add_subplot(111)
    if by_category:
        ax.pie(list(by_category.values()), labels=list(by_category), autopct="%1.0f%%",
               startangle=90, textprops={"fontsize": 8})
        ax.set_title(f"{title}: {money(sum(by_category.values()))} руб.", fontsize=11)
    else:
        no_data(ax, title)
    return fig


def month_figure(by_month):
    # столбцы доходов и расходов по месяцам, by_month = {'2026-10': [доходы, расходы]}
    fig = Figure(figsize=(4, 2.6), layout="tight")
    ax = fig.add_subplot(111)
    if by_month:
        months = sorted(by_month)[-6:]
        x = list(range(len(months)))
        ax.bar([i - 0.2 for i in x], [by_month[m][0] for m in months], 0.4, label="Доходы", color="#2e9e5b")
        ax.bar([i + 0.2 for i in x], [by_month[m][1] for m in months], 0.4, label="Расходы", color="#d64545")
        ax.set_xticks(x)
        ax.set_xticklabels(months, fontsize=8)
        ax.tick_params(axis="y", labelsize=8)
        ax.legend(fontsize=8)
        ax.grid(axis="y", alpha=0.3)
        ax.set_title("Доходы и расходы по месяцам", fontsize=11)
    else:
        no_data(ax, "Доходы и расходы по месяцам")
    return fig


def balance_figure(items):
    # линия накопленного баланса по дням
    fig = Figure(figsize=(4, 2.6), layout="tight")
    ax = fig.add_subplot(111)
    if not items:
        no_data(ax, "Динамика баланса")
        return fig
    per_day = {}
    for i in items:
        per_day[i["date"]] = per_day.get(i["date"], 0) + (i["amount"] if i["type"] == "Доход" else -i["amount"])
    days = sorted(per_day)
    total, values = 0, []
    for d in days:
        total += per_day[d]
        values.append(round(total, 2))
    days, values = days[-60:], values[-60:]   # показываем последние 60 дней
    x = list(range(len(days)))
    ax.plot(x, values, marker="o", color="#4a6fd6")
    ax.axhline(0, color="#888888", linewidth=0.8)
    step = max(1, len(days) // 5)   # подписи не на каждой точке
    ax.set_xticks(x[::step])
    ax.set_xticklabels(days[::step], fontsize=7, rotation=20)
    ax.tick_params(axis="y", labelsize=8)
    ax.grid(alpha=0.3)
    ax.set_title("Динамика баланса", fontsize=11)
    return fig


# интерфейс на kv
Builder.load_string(r'''
<Row>:
    size_hint_y: None
    height: dp(60)
    padding: dp(10), dp(4)
    canvas.before:
        Color:
            rgba: (0.12, 0.27, 0.18, 1) if root.kind == 'Доход' else (0.30, 0.14, 0.14, 1)
        Rectangle:
            pos: self.pos
            size: self.size
    Label:
        text: root.title
        halign: 'left'
        valign: 'middle'
        text_size: self.size
        max_lines: 2
    Label:
        text: root.amount_text
        bold: True
        size_hint_x: None
        width: dp(130)
        halign: 'right'
        valign: 'middle'
        text_size: self.size
        color: (0.37, 0.83, 0.55, 1) if root.kind == 'Доход' else (1, 0.45, 0.45, 1)
    Button:
        text: 'x'
        size_hint_x: None
        width: dp(40)
        on_release: app.delete(root.index)

<ItemList@RecycleView>:
    viewclass: 'Row'
    RecycleBoxLayout:
        default_size: None, dp(60)
        default_size_hint: 1, None
        size_hint_y: None
        height: self.minimum_height
        orientation: 'vertical'
        spacing: dp(3)

<MainView>:
    orientation: 'horizontal' if self.width > dp(750) else 'vertical'
    padding: dp(10)
    spacing: dp(10)
    BoxLayout:
        orientation: 'vertical'
        spacing: dp(6)
        Label:
            text: 'ExpenseTracker'
            font_size: sp(22)
            bold: True
            size_hint_y: None
            height: dp(34)
        Label:
            markup: True
            halign: 'center'
            size_hint_y: None
            height: dp(26)
            text: 'Доходы: [color=#5fd38d]' + root.income + '[/color]    Расходы: [color=#ff7373]' + root.expense + '[/color]'
        Label:
            markup: True
            font_size: sp(18)
            size_hint_y: None
            height: dp(30)
            text: 'Баланс: [b]' + root.balance + ' руб.[/b]    Рентабельность: [b]' + root.margin + '[/b]'
        GridLayout:
            cols: 3
            size_hint_y: None
            height: dp(100)
            spacing: dp(6)
            Button:
                text: '+ Доход'
                background_color: 0.3, 0.7, 0.4, 1
                on_release: app.add('Доход')
            Button:
                text: '+ Расход'
                background_color: 0.85, 0.35, 0.35, 1
                on_release: app.add('Расход')
            Button:
                text: 'Импорт CSV'
                on_release: app.import_dialog()
            Button:
                text: 'Экспорт CSV'
                on_release: app.export_csv()
            Button:
                text: 'В облако'
                on_release: app.upload()
            Button:
                text: 'Из облака'
                on_release: app.download()
        Spinner:
            text: 'Все операции'
            values: ('Все операции', 'Доходы', 'Расходы')
            size_hint_y: None
            height: dp(36)
            on_text: root.set_filter(self.text)
        Label:
            text: root.empty_text
            color: 0.65, 0.65, 0.65, 1
            size_hint_y: None
            height: dp(26) if root.empty_text else 0
            opacity: 1 if root.empty_text else 0
        ItemList:
            id: rv
        Label:
            text: app.status
            font_size: sp(13)
            size_hint_y: None
            height: dp(40)
            text_size: self.width, None
            halign: 'center'
    BoxLayout:
        orientation: 'vertical'
        spacing: dp(4)
        Spinner:
            id: pie_kind
            text: 'Расходы'
            values: ('Расходы', 'Доходы')
            size_hint_y: None
            height: dp(36)
            on_text: root.draw_charts()
        BoxLayout:
            id: pie
        BoxLayout:
            id: bars
        BoxLayout:
            id: line

<AddPopup>:
    size_hint: 0.92, None
    height: dp(400)
    auto_dismiss: False
    BoxLayout:
        orientation: 'vertical'
        spacing: dp(6)
        Spinner:
            id: category
            size_hint_y: None
            height: dp(42)
        TextInput:
            id: amount
            hint_text: 'Сумма, руб. (например 1500,50)'
            multiline: False
            size_hint_y: None
            height: dp(42)
        TextInput:
            id: description
            hint_text: 'Описание (необязательно)'
            multiline: False
            size_hint_y: None
            height: dp(42)
        TextInput:
            id: day
            hint_text: 'Дата ГГГГ-ММ-ДД'
            multiline: False
            size_hint_y: None
            height: dp(42)
        Label:
            id: error
            color: 1, 0.45, 0.45, 1
        BoxLayout:
            size_hint_y: None
            height: dp(46)
            spacing: dp(8)
            Button:
                text: 'Отмена'
                on_release: root.dismiss()
            Button:
                text: 'Сохранить'
                on_release: root.save()

<ImportPopup>:
    title: 'Импорт из CSV: выберите файл'
    size_hint: 0.95, 0.9
    auto_dismiss: False
    BoxLayout:
        orientation: 'vertical'
        spacing: dp(6)
        Label:
            text: 'Файлы из папки проекта. Если ничего не выбрано, будет импортирован sample_data.csv'
            font_size: sp(13)
            text_size: self.width, None
            halign: 'center'
            size_hint_y: None
            height: dp(36)
        FileChooserListView:
            id: chooser
            filters: ['*.csv', '*.CSV']
        Label:
            id: error
            color: 1, 0.45, 0.45, 1
            text_size: self.width, None
            halign: 'center'
            size_hint_y: None
            height: max(dp(26), self.texture_size[1])
        BoxLayout:
            size_hint_y: None
            height: dp(46)
            spacing: dp(8)
            Button:
                text: 'Отмена'
                on_release: root.dismiss()
            Button:
                text: 'Импортировать'
                on_release: root.start_import()
''')


# окна и экран
class Row(BoxLayout):
    # одна строка списка
    index = NumericProperty(0)
    kind = StringProperty("Расход")
    title = StringProperty("")
    amount_text = StringProperty("")


class MainView(BoxLayout):
    income = StringProperty("0,00")
    expense = StringProperty("0,00")
    balance = StringProperty("0,00")
    margin = StringProperty("-")
    empty_text = StringProperty("")
    filter_kind = None

    def set_filter(self, label):
        self.filter_kind = {"Доходы": "Доход", "Расходы": "Расход"}.get(label)
        self.refresh()

    def refresh(self):
        # обновляем цифры, список и графики, вызывается после любого изменения
        app = App.get_running_app()
        rv = self.ids.get("rv")
        if app is None or rv is None or not hasattr(app, "items"):
            return   # экран еще собирается
        income, expense, balance, margin = totals(app.items)
        self.income, self.expense = money(income), money(expense)
        self.balance, self.margin = money(balance), margin
        rows = []
        for index, i in reversed(list(enumerate(app.items))):   # новые записи сверху
            if self.filter_kind and i["type"] != self.filter_kind:
                continue
            sign = "+" if i["type"] == "Доход" else "-"
            rows.append({
                "index": index,
                "kind": i["type"],
                "title": f"{i['category']}  {i['date']}" + (f"\n{i['description']}" if i["description"] else ""),
                "amount_text": f"{sign}{money(i['amount'])} руб.",
            })
        rv.data = rows
        self.empty_text = "" if rows else "Операций пока нет, добавьте первую или импортируйте csv"
        self.draw_charts()

    def draw_charts(self):
        app = App.get_running_app()
        if app is None or "line" not in self.ids or not hasattr(app, "items"):
            return   # экран еще не создан
        kind = "Доход" if self.ids.pie_kind.text == "Доходы" else "Расход"
        by_category, by_month = {}, {}
        for i in app.items:
            if i["type"] == kind:
                by_category[i["category"]] = by_category.get(i["category"], 0) + i["amount"]
            m = by_month.setdefault(i["date"][:7], [0, 0])
            m[0 if i["type"] == "Доход" else 1] += i["amount"]
        figures = ((self.ids.pie, pie_figure(by_category, self.ids.pie_kind.text)),
                   (self.ids.bars, month_figure(by_month)),
                   (self.ids.line, balance_figure(app.items)))
        for box, fig in figures:
            box.clear_widgets()
            box.add_widget(to_widget(fig))


class AddPopup(Popup):
    # окно добавления дохода или расхода
    def __init__(self, kind, **kwargs):
        super().__init__(**kwargs)
        self.kind = kind
        self.title = "Новый " + ("доход" if kind == "Доход" else "расход")
        self.ids.category.values = CATEGORIES[kind]
        self.ids.category.text = CATEGORIES[kind][0]
        self.ids.day.text = date.today().isoformat()

    def save(self):
        try:
            amount = parse_amount(self.ids.amount.text)
        except ValueError:
            self.ids.error.text = "Сумма: число больше 0, не больше 2 знаков после запятой"
            return
        try:
            day = parse_date(self.ids.day.text)
        except ValueError:
            self.ids.error.text = "Дата в формате ГГГГ-ММ-ДД или ДД.ММ.ГГГГ"
            return
        App.get_running_app().save_item({
            "type": self.kind,
            "category": self.ids.category.text,
            "description": " ".join(self.ids.description.text.split())[:200],
            "amount": amount,
            "date": day,
        })
        self.dismiss()


class ImportPopup(Popup):
    # окно выбора csv файла для импорта, открывается в папке проекта
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.ids.chooser.path = BASE_DIR
        if os.path.isfile(SAMPLE_FILE):
            self.ids.chooser.selection = [SAMPLE_FILE]   # sample_data.csv выбран сразу

    def start_import(self):
        if self.ids.chooser.selection:
            path = self.ids.chooser.selection[0]
        elif os.path.isfile(SAMPLE_FILE):
            path = SAMPLE_FILE   # ничего не выбрано, берем sample_data.csv из папки проекта
        else:
            self.ids.error.text = "Выберите файл в списке"
            return
        ok, message = App.get_running_app().import_csv(path)
        if ok:
            self.dismiss()
        else:
            self.ids.error.text = message


# приложение
class ExpenseApp(App):
    status = StringProperty("")

    def build(self):
        Window.clearcolor = (0.09, 0.10, 0.12, 1)
        store_path = os.path.join(self.user_data_dir, "expenses.json")
        try:
            self.store = JsonStore(store_path)
        except ValueError:   # файл поврежден, сохраняем копию и начинаем заново
            os.replace(store_path, store_path + ".bak")
            self.store = JsonStore(store_path)
        saved = self.store.get("data")["items"] if self.store.exists("data") else []
        self.items = [r for r in map(check, saved) if r]
        return MainView()

    def on_start(self):
        self.root.refresh()

    # работа с данными
    def save_to_disk(self):
        self.store.put("data", items=self.items)

    def add(self, kind):
        AddPopup(kind).open()

    def save_item(self, item):
        self.items.append(item)
        self.save_to_disk()
        self.root.refresh()
        self.status = "Запись добавлена"

    def delete(self, index):
        if 0 <= index < len(self.items):
            del self.items[index]
            self.save_to_disk()
            self.root.refresh()
            self.status = "Запись удалена"

    # экспорт и импорт csv
    def export_folder(self):
        # на компьютере сохраняем в папку проекта рядом с main.py, иначе во внутреннюю папку приложения
        if platform in ("win", "linux", "macosx") and os.access(BASE_DIR, os.W_OK):
            return BASE_DIR
        return self.user_data_dir

    def export_csv(self):
        path = os.path.join(self.export_folder(), datetime.now().strftime("expenses_%Y%m%d_%H%M%S.csv"))
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["Дата", "Тип", "Категория", "Описание", "Сумма"])
                for i in self.items:
                    w.writerow([i["date"], i["type"], csv_safe(i["category"]),
                                csv_safe(i["description"]), f"{i['amount']:.2f}".replace(".", ",")])
            self.status = "Файл сохранён: " + path
        except OSError:
            self.status = "Не удалось сохранить файл"

    def import_dialog(self):
        ImportPopup().open()

    def import_csv(self, path):
        # читаем csv и добавляем записи, возвращаем (успех, сообщение)
        try:
            if os.path.getsize(path) > 5_000_000:
                return False, "Файл слишком большой (больше 5 МБ)"
            with open(path, encoding="utf-8-sig") as f:
                text = f.read()
            delimiter = ";" if text.count(";") >= text.count(",") else ","
            reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
            need = {"Дата", "Тип", "Категория", "Описание", "Сумма"}
            if not reader.fieldnames or not need.issubset(set(reader.fieldnames)):
                return False, "Нужны столбцы: Дата, Тип, Категория, Описание, Сумма"
            exists = {(i["date"], i["type"], i["category"], i["description"], i["amount"]) for i in self.items}
            added = skipped = duplicates = 0
            for n, row in enumerate(reader):
                if n >= MAX_IMPORT_ROWS:
                    skipped += 1
                    break
                try:
                    item = {
                        "type": (row["Тип"] or "").strip().capitalize(),
                        "category": csv_unsafe((row["Категория"] or "").strip())[:50],
                        "description": csv_unsafe(" ".join((row["Описание"] or "").split()))[:200],
                        "amount": parse_amount(row["Сумма"] or ""),
                        "date": parse_date(row["Дата"] or ""),
                    }
                except (ValueError, TypeError, AttributeError):
                    skipped += 1
                    continue
                if item["type"] not in CATEGORIES or not item["category"]:
                    skipped += 1
                    continue
                key = (item["date"], item["type"], item["category"], item["description"], item["amount"])
                if key in exists:
                    duplicates += 1
                    continue
                exists.add(key)
                self.items.append(item)
                added += 1
        except (OSError, UnicodeDecodeError, csv.Error):
            return False, "Не удалось прочитать файл (нужен csv в кодировке UTF-8)"
        if added:
            self.save_to_disk()
        self.root.refresh()
        self.status = f"Импорт: добавлено {added}, пропущено {skipped}, повторов {duplicates}"
        return True, self.status

    # облако (firebase)
    def cloud(self, method, data, on_done, text):
        # запрос в отдельном потоке, чтобы окно не зависало
        if not FIREBASE_URL:
            self.status = "Впишите FIREBASE_URL в начале main.py"
            return
        url = FIREBASE_URL.strip().rstrip("/") + "/expenses.json"
        self.status = text

        def work():
            result, error = firebase_request(method, url, data)
            Clock.schedule_once(lambda dt: on_done(result, error))

        threading.Thread(target=work, daemon=True).start()

    def upload(self):
        # отправляем все записи в облако, старые данные в облаке заменятся
        def done(result, error):
            self.status = error or f"В облако отправлено записей: {len(self.items)}"
        self.cloud("PUT", self.items, done, "Отправка...")

    def download(self):
        # загружаем записи из облака, локальные заменятся
        self.cloud("GET", None, self.downloaded, "Загрузка...")

    def downloaded(self, result, error):
        if error:
            self.status = error
            return
        if not result:
            self.status = "В облаке пока пусто, сначала нажмите «В облако»"
            return
        if isinstance(result, dict):
            result = list(result.values())
        if not isinstance(result, list):
            self.status = "Облако вернуло данные неверного формата"
            return
        self.items = [r for r in map(check, result) if r]   # проверяем данные из облака
        self.save_to_disk()
        self.root.refresh()
        self.status = f"Из облака загружено записей: {len(self.items)}"


if __name__ == "__main__":
    if platform in ("win", "linux", "macosx"):
        Window.size = (1000, 700)
    ExpenseApp().run()
