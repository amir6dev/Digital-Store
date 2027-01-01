# فروشگاه دیجیتال تلگرام • فاز ۶

برای ساخت کاتالوگ و ورود موجودی [راهنمای فاز ۲](PHASE2.md) و برای سفارش و رزرو [راهنمای فاز ۳](PHASE3.md) را ببینید. [راهنمای فاز ۴](PHASE4.md) وب‌هوک، پرداخت با استارز، استرداد و گزارش روزانه را پوشش می‌دهد. پرداخت به‌صورت پیش‌فرض خاموش است. [راهنمای فاز ۵](PHASE5.md) تنظیم پردازشگر مستقل تحویل، فایل، فعال‌سازی دستی و پشتیبانی را توضیح می‌دهد. [راهنمای فاز ۶](PHASE6.md) تنظیم اشتراک، تمدید با سفارش جدید، یادآوری و داشبورد مالی را پوشش می‌دهد. پیش از فروش واقعی مسیر کامل را با ربات آزمایشی و موجودی ساختگی بررسی کنید.

## آزمون سریع بدون تلگرام و Docker

در پوشه اصلی با Python 3.12 روی Windows PowerShell اجرا کنید.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```

روی لینوکس و macOS مسیر مفسر را به شکل زیر انتخاب کنید.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest -q
ruff check .
ruff format --check .
```

در حالت معمول آزمون‌ها دیتابیس موقت SQLite می‌سازند. برای PostgreSQL یک نمونه محلی موقت با دیتابیس جداگانه store_ci و مجوز ساخت schema در اختیار تست بگذارید. فقط متغیر TEST_DATABASE_URL را در محیط تست تنظیم کنید. شکل نشانی باید postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/store_ci باشد. هر تست فقط schema تصادفی متعلق به خودش را حذف می‌کند. آزمون‌ها به DATABASE_URL برنامه برنمی‌گردند.

## اجرای دمو بدون Docker روی ویندوز

```powershell
$env:APP_ENV = 'dev'
$env:DEMO_ENABLED = 'true'
$env:DATABASE_URL = 'sqlite:///demo.db'
$env:MIGRATION_DATABASE_URL = $env:DATABASE_URL
.\.venv\Scripts\python.exe -m store.main migrate
.\.venv\Scripts\python.exe -m store.main check
```

برای اجرای واقعی polling فقط از ربات آزمایشی جداگانه استفاده کنید. توکن را در گفت‌وگو، خط فرمان ذخیره‌شونده یا Git نگذارید. در PowerShell آن را با ورودی پوشیده بخوانید.

```powershell
$env:BOT_TOKEN = [System.Net.NetworkCredential]::new('', (Read-Host 'Bot token' -AsSecureString)).Password
try { .\.venv\Scripts\python.exe -m store.main run } finally { Remove-Item Env:BOT_TOKEN }
```

با دستور /start در چت خصوصی، یک پلن انتخاب و کد ساختگی دریافت کنید. افزودن موجودی دمو فقط برای شناسه‌های عددی تلگرام در ADMIN_IDS فعال است. شناسه‌ها با ویرگول جدا می‌شوند. رزرو فعال ۱۰ دقیقه اعتبار دارد و انقضا هنگام درخواست بعدی اعمال می‌شود.

برای هسته محلی DEMO_ENABLED را false کنید، ADMIN_IDS را پاک و برای هر دو نشانی از فایل جداگانه sqlite:///core.db استفاده کنید. پس از migrate و check برای اولین مالک OWNER_ID را به شناسه عددی خود تنظیم و فرمان python -m store.main bootstrap را با مفسر محیط مجازی اجرا کنید. اجرای مستقیم پایتون فقط متغیرهای محیطی را می‌خواند و فایل .env را به‌طور خودکار بارگیری نمی‌کند.

## هسته با Docker Compose

نمونه .env.example را به .env کپی کنید. برای POSTGRES_PASSWORD، MIGRATION_PASSWORD و APP_PASSWORD سه مقدار تصادفی مستقل هگزادسیمال بسازید. برای هر مقدار یک بار فرمان زیر را اجرا کنید. مقادیر را به کسی ندهید. OWNER_ID را هم برای ایجاد مالک مشخص کنید.

```bash
python -c "import secrets; print(secrets.token_hex(24))"
docker compose -p storecore config -q
docker compose -p storecore --profile admin --profile telegram build
docker compose -p storecore up -d --wait db
docker compose -p storecore run --rm --no-deps migrate
docker compose -p storecore run --rm --no-deps check
docker compose -p storecore --profile admin run --rm --no-deps owner
```

پس از موفقیت مراحل بالا، اجرای ربات به BOT_TOKEN نیاز دارد. در حالت polling فقط یک نمونه اجرا کنید.

```bash
docker compose -p storecore --profile telegram up -d bot
docker compose -p storecore --profile telegram logs --tail 50 bot
docker compose -p storecore --profile telegram down
```

برای دموی Docker نام پروژه مستقل storedemo، فایل تنظیمات جدا و DEMO_ENABLED=true در dev استفاده کنید. مرحله owner مخصوص هسته است. هر محیط باید نام پروژه، volume، ربات و رمزهای مستقل داشته باشد. متغیرهای پوسته بر فایل .env اولویت دارند. فایل init.sql در اولین ایجاد volume، نقش‌های پایگاه داده را می‌سازد. تغییر فایل .env رمز ذخیره‌شده را تغییر نمی‌دهد.

## ساختار و نگهداری

- store/main.py نقطه ورود برای migrate، check، bootstrap، expire، run، webhook، register-webhook، deliver و reconcile است.
- store/config.py محیط‌های dev، test، staging و prod را بررسی می‌کند. در test اجرای آنلاین ربات ممنوع است. staging و prod به PostgreSQL نیاز دارند.
- migrations شامل 001 و 002 برای دمو است. migrations_core شامل core001 تا core006 است. مهاجرت را از فرمان برنامه اجرا کنید تا پیش از تغییر، نوع و هویت دیتابیس بررسی شود.
- store/access.py مجوزها و ثبت رخداد را مدیریت می‌کند. شناسه عامل باید از هویت معتبر دریافت شود. در این نسخه اعطا و لغو نقش در سطح سرویس است و مدیریت فروشگاه در گفت‌وگوی خصوصی با /admin انجام می‌شود.
- برای تغییر وابستگی‌ها ابتدا فایل‌های in را ویرایش و سپس به ترتیب uv pip compile requirements.in -o requirements.txt و uv pip compile requirements-dev.in -o requirements-dev.txt را اجرا کنید. تغییر هر دو قفل را بازبینی کنید.
- گردش کار CI روی push و pull request تعریف شده است. deploy/smoke.sh فقط برای پروژه موقت CI است و volume همان پروژه موقت را در پایان حذف می‌کند.

## رفع مشکل و بازگشت

در Configuration rejected وجود متغیرهای محیطی، نوع نشانی و تناسب دمو با محیط را بررسی کنید. در SchemaError دریافت پیام را متوقف نگه دارید. مشخصات محیط و تاریخچه Alembic را با نسخه مورد انتظار مقایسه کنید. جدول هویت را برای عبور از خطا ویرایش نکنید.

پیش از ارتقا، نسخه کد و پشتیبان PostgreSQL را ثبت و بازیابی آن را در دیتابیس جدا بررسی کنید. در صورت شکست، سرویس را متوقف کنید و نسخه قبلی سازگار را با همان volume راه بیندازید. اگر ساختار ناسازگار است، نسخه قبلی را به دیتابیس بازیابی‌شده جدا متصل و پس از بررسی سلامت فعال کنید. برای بازگشت از فاز ۴، ابتدا رویدادهای مالی جدید را مطابق راهنمای فاز ۴ تطبیق دهید. از حذف volume اصلی و downgrade اجباری اجتناب کنید.
