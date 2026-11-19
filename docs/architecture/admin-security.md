# Защита админки

Авторизации нет (правило 9), поэтому чужая страница в браузере автора не должна менять данные (`web/security.py`, подключено в `web/app.py`).
- `Host` — `TrustedHostMiddleware` (внешний): хост из `ADMIN_URL`, `127.0.0.1`, `localhost`, `testserver`; иначе 400. Защита от DNS-rebinding.
- `OriginCheckMiddleware`: для методов кроме GET/HEAD/OPTIONS `Origin` должен быть в `allowed_origins` (`ADMIN_URL` без пути, `http://127.0.0.1:8000`, `http://localhost:8000`), иначе 403 (`Origin: null` — тоже 403). Нет `Origin`, но `Sec-Fetch-Site` не `same-origin`/`none` — 403. Нет обоих заголовков (curl, healthcheck, TestClient) — запрос проходит: браузер их шлёт всегда.
- Всем ответам: `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`.
- Без логина, сессий и CSRF-токенов; доступ по-прежнему только с `127.0.0.1` (`ports:` в compose).

