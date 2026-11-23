# Деплой на сервер (VPS, Ubuntu 24.04 + Docker)

Инструкция для переезда с ПК на VPS и для обычной эксплуатации. Команды выполняются на сервере под пользователем `deploy`, если не сказано иначе. Время в cron и в настройках — UTC.

## 1. Требования к серверу

- 2 vCPU, 4 ГБ ОЗУ, 40 ГБ диска и больше; дата-центр в ЕС.
- Ubuntu 24.04, доступ по SSH с вашим ключом.
- Исходящий доступ в интернет: Telegram, API провайдеров LLM (по умолчанию DeepSeek), Docker Hub, GitHub, healthchecks.io.

## 2. Подготовка сервера

Первый вход — под `root` (или под пользователем облачного образа).

**Пользователь `deploy` с uid 1000.** Контейнеры `web`, `worker`, `mcp` работают от uid 1000, и каталоги `secrets/` и `core/db/migrations/versions` должны ему принадлежать.

```
adduser --disabled-password --gecos "" deploy
id deploy            # должно быть uid=1000
usermod -aG sudo deploy
mkdir -p /home/deploy/.ssh && cp ~/.ssh/authorized_keys /home/deploy/.ssh/
chown -R deploy:deploy /home/deploy/.ssh && chmod 700 /home/deploy/.ssh
```

Если `id deploy` показывает не 1000: в облачных образах uid 1000 часто занят пользователем `ubuntu`. Зайдите под `deploy`, убедитесь, что вход работает, и удалите его (`sudo userdel -r ubuntu`), затем пересоздайте `deploy` или поменяйте uid (`sudo usermod -u 1000 deploy`).

**Вход только по ключу.** В `/etc/ssh/sshd_config.d/99-hardening.conf`:

```
PasswordAuthentication no
PermitRootLogin no
```

Проверьте вход под `deploy` в соседнем окне, затем `sudo systemctl reload ssh`.

**Файрвол: только SSH.**

```
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw enable
```

Порт 8000 наружу не открываем и не публикуем — см. раздел 7.

**Автообновления безопасности с ночной перезагрузкой.**

```
sudo apt update && sudo apt install -y unattended-upgrades
sudo dpkg-reconfigure -plow unattended-upgrades
```

В `/etc/apt/apt.conf.d/50unattended-upgrades` задайте:

```
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "23:30";
```

Время — по часовому поясу сервера; он должен быть UTC (`timedatectl`, при необходимости `sudo timedatectl set-timezone UTC`). Контейнеры поднимутся сами (в compose `restart: unless-stopped`). Бэкап идёт в 23:00 UTC, до перезагрузки.

**Swap 2 ГБ.**

```
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

**Docker из официального репозитория** (не пакет `docker.io` из Ubuntu): установите `docker-ce`, `docker-ce-cli`, `containerd.io`, `docker-buildx-plugin` и `docker-compose-plugin` по инструкции https://docs.docker.com/engine/install/ubuntu/ (раздел «Install using the apt repository»). Затем:

```
sudo usermod -aG docker deploy      # перелогиньтесь
docker compose version
```

**Ротация логов** настроена в `docker-compose.yml` (драйвер `json-file`, `max-size` 10m, `max-file` 5 у всех сервисов), на сервере ничего делать не нужно.

**Утилиты:** `sudo apt install -y git curl rclone`.

## 3. Код, `.env`, права

**Клон в `/opt/geo` через deploy key (только чтение).** Имя каталога важно: compose берёт из него имя проекта `geo`, на него опирается фильтр cron в разделе 8.

```
sudo mkdir /opt/geo && sudo chown deploy:deploy /opt/geo
ssh-keygen -t ed25519 -f ~/.ssh/geo_deploy -N "" -C "geo deploy key"
cat ~/.ssh/geo_deploy.pub
```

Добавьте публичный ключ в GitHub: репозиторий, Settings, Deploy keys, **без** галочки «Allow write access». Затем:

```
printf 'Host github.com\n  IdentityFile ~/.ssh/geo_deploy\n  IdentitiesOnly yes\n' >> ~/.ssh/config
git clone git@github.com:<владелец>/<репозиторий>.git /opt/geo
cd /opt/geo
```

**`.env`.** Скопируйте с ПК (`scp`) или создайте из `.env.example` и сразу закройте:

```
chmod 600 .env
```

При переносе с ПК оставьте прежние `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` и `SECRETS_KEY`. Иначе зашифрованные секреты в базе (ключи Telegram, токены ботов, ключи LLM-провайдеров) не прочитаются. `ADMIN_URL` задайте по разделу 7. Для работы MCP нужен `MCP_DB_PASSWORD`. Файл `.env` в git не попадает; не вставляйте его содержимое в чат и тикеты.

**Владелец каталогов.** Контейнеры работают от uid 1000:

```
mkdir -p secrets backups
chown 1000:1000 secrets core/db/migrations/versions
```

## 4. Перенос базы с ПК

На ПК остановите воркер, чтобы база не менялась во время дампа.

**Никогда не запускайте воркер одновременно на ПК и на сервере с одной сессией Telegram**: Telegram может разорвать сессию, которую используют с двух адресов, и обе копии начнут собирать одни и те же посты. Перед стартом сервера на ПК обязательно выполните `docker compose stop worker` (а лучше `docker compose down` без `-v`) и больше его не поднимайте.

**Дамп на ПК.** `pg_dump` выполняется внутри контейнера, файл забирается `docker compose cp`:

```
docker compose stop worker
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/geo.dump'
docker compose cp db:/tmp/geo.dump geo.dump
docker compose exec -T db rm -f /tmp/geo.dump
```

Не используйте `pg_dump ... > geo.dump` в PowerShell: перенаправление пишет файл в UTF-16 и портит двоичный дамп. Тот же результат даёт `ops/backup.sh` (файл в `backups/`).

**Файл на сервер:** `scp geo.dump deploy@<host>:/opt/geo/`.

**Восстановление на сервере.** Поднимите только базу, залейте дамп, потом поднимайте всё остальное:

```
cd /opt/geo
docker compose up -d db
docker compose cp geo.dump db:/tmp/geo.dump
docker compose exec -T db sh -c 'pg_restore --no-owner --no-privileges --clean --if-exists -U "$POSTGRES_USER" -d "$POSTGRES_DB" /tmp/geo.dump'
docker compose exec -T db rm -f /tmp/geo.dump
docker compose up -d --build
```

Предупреждения `pg_restore` о несуществующих объектах при `--clean --if-exists` на пустой базе нормальны. После переноса удалите `geo.dump` с ПК и сервера (в нём вся база).

## 5. Внешний мониторинг (`HEALTHCHECK_URL`) и бэкапы

**`HEALTHCHECK_URL`.** Заведите на healthchecks.io проверку для воркера и впишите её адрес (`https://hc-ping.com/<uuid>`) в `.env`, затем `docker compose up -d worker`. Воркер раз в минуту пингует адрес; если Telegram или LLM не в порядке, он пингует `<url>/fail`. Нет пингов дольше периода проверки — монитор пришлёт письмо. Рекомендуемые настройки проверки: период 5 минут, grace 10 минут. Адрес секретный: воркер не пишет его в логи.

Пинг шлёт LLM-цикл воркера (основной поток). Сбор из Telegram идёт в отдельном потоке: если он завис, пинги продолжаются, а зависание ловит healthcheck контейнера (раздел 8).

Ещё две проверки: для бэкапа (`HC_BACKUP_URL`, период 1 день, grace 2 часа) и для проверки восстановления (`HC_RESTORE_URL`, период 7 дней, grace 1 день).

**rclone (внешнее хранилище копий).** Один раз под `deploy`:

```
rclone config
```

Создайте remote с именем **`remote`** (любой бэкенд: Google Drive, S3, Backblaze B2 и т. п.). Проверьте: `rclone mkdir remote:geo-backups && rclone lsd remote:`. Скрипт `ops/backup.sh` копирует дамп в `remote:geo-backups/`; другой путь — переменная `BACKUP_REMOTE`, пустая — без загрузки.

**Скрипты.**

- `ops/backup.sh`: `pg_dump` в `backups/geo-<UTC>.dump`, загрузка через rclone, удаление локальных копий старше `KEEP_LOCAL_DAYS` (7) и внешних старше `KEEP_REMOTE_DAYS` (60). Пинги `HC_BACKUP_URL`.
- `ops/restore-check.sh`: поднимает временный контейнер `postgres:16`, разворачивает последний дамп и проверяет, что в таблице `posts` есть строки. Пинги `HC_RESTORE_URL`. Запускайте, когда в базе уже есть посты: на пустой базе он завершится с кодом 1 (0 постов).
- `ops/deploy.sh` — см. раздел 9.

## 6. Первый запуск

Если база переносится с ПК, сначала раздел 4. Иначе:

```
cd /opt/geo
docker compose up -d --build
docker compose ps
```

Миграции применяются сами при старте `web`. Затем чек-лист из раздела 11.

## 7. Доступ к админке

В админке нет авторизации, поэтому порт 8000 публикуется только на `127.0.0.1` сервера (так в `docker-compose.yml`). **Нельзя менять его на `8000:8000` или `0.0.0.0:8000`**: Docker сам пишет правила iptables в обход ufw, и порт окажется открытым в интернет, даже если `ufw` его не разрешал. Любой, кто его найдёт, получит админку со всеми секретами.

**Вариант А. SSH-туннель.** На ПК:

```
ssh -N -L 8001:127.0.0.1:8000 deploy@<host>
```

Админка — http://127.0.0.1:8001. В `.env` на сервере: `ADMIN_URL=http://127.0.0.1:8001` (иначе изменяющие запросы будут отклонены проверкой `Origin`), затем `docker compose up -d web`. Не занимайте на ПК порт 8000, если там ещё работает локальная копия.

**Вариант Б. Tailscale.** Установите Tailscale на сервер и на свои устройства, затем на сервере:

```
sudo tailscale serve --bg http://127.0.0.1:8000
```

Админка — `https://geo.<tailnet>.ts.net` (имя машины в tailnet — `geo`). В `.env`: `ADMIN_URL=https://geo.<tailnet>.ts.net`, затем `docker compose up -d web`. Не используйте `tailscale funnel`: он открывает сервис в интернет.

## 8. Cron

`crontab -e` пользователя `deploy`. Время cron — UTC (проверьте `timedatectl`). Переменные `HC_*` пишутся в начале файла:

```
HC_BACKUP_URL=https://hc-ping.com/<uuid-бэкапа>
HC_RESTORE_URL=https://hc-ping.com/<uuid-проверки>

0 23 * * * cd /opt/geo && bash ops/backup.sh >> /home/deploy/backup.log 2>&1
30 3 * * 0 cd /opt/geo && bash ops/restore-check.sh >> /home/deploy/restore-check.log 2>&1
*/5 * * * * docker ps -q -f health=unhealthy -f label=com.docker.compose.project=geo | xargs -r docker restart
```

- Бэкап — каждый день в 23:00 UTC (до ночной перезагрузки в 23:30).
- Проверка восстановления — по воскресеньям в 03:30 UTC.
- Третья строка раз в 5 минут перезапускает зависшие контейнеры проекта `geo` (воркер помечается `unhealthy`, если любой из двух его циклов не обновлял пульс 30 минут; сам Docker его не перезапускает).

Логи `*.log` в домашнем каталоге небольшие; при желании настройте `logrotate` или перенаправьте в `/dev/null` (ошибки всё равно придут пингом `/fail`).

**Healthcheck воркера.** В воркере два цикла, у каждого свой пульс: `/tmp/heartbeat` (LLM-цикл) и `/tmp/heartbeat-collect` (поток сбора). Контейнер `unhealthy`, если любой из файлов не обновлялся 30 минут (1800 с) или отсутствует. При остановке (`docker compose down`, `ops/deploy.sh`, перезапуск из cron) воркер дожидается конца начатого сбора до 120 с; `stop_grace_period: 150s` в `docker-compose.yml` даёт ему это время, поэтому остановка воркера может занять до 2,5 минут.

Проверка на сервере (из `/opt/geo`):

```
docker inspect --format '{{json .State.Health}}' geo-worker-1
docker compose exec worker ls -l --time-style=+%T /tmp/heartbeat /tmp/heartbeat-collect
```

В первой команде — `"Status":"healthy"` и последние проверки с `"ExitCode":0`; во второй — время изменения обоих файлов не старше нескольких минут (UTC). `/tmp/heartbeat` обновляется после каждого LLM-шага, `/tmp/heartbeat-collect` — после каждого прохода сбора и каждой пачки истории.

## 9. Обновление: `ops/deploy.sh`

```
cd /opt/geo && bash ops/deploy.sh
```

Скрипт по порядку: `bash ops/backup.sh`, `git pull --ff-only`, `docker compose up -d --build`, `docker image prune -f`, затем до 90 секунд опрашивает `http://127.0.0.1:8000/health` (`HEALTH_URL` меняет адрес). Не дождался — пишет сообщение и завершается с кодом 1; смотрите `docker compose ps` и `docker compose logs --tail=100 web`. Если бэкап упал, обновление не начинается. `.env` скрипт не читает.

После обновления со сбором P19 (опрос каждые 20 минут, параллельное чтение каналов) проверьте сбор вживую: `docs/CHECKLIST.md`, «Живые проверки», пункт «Быстрый сбор».

Откат: `git log`, `git checkout <коммит>` или `git revert`, затем `docker compose up -d --build`. Миграции вниз автоматически не откатываются; если миграция была неудачной, восстановите базу из бэкапа (раздел 4, шаги на сервере).

## 10. MCP для Claude (чтение данных с сервера)

В `.mcp.json` на ПК добавьте сервер `geo-prod` (старый `geo` — локальный):

```
{
  "mcpServers": {
    "geo-prod": {
      "command": "ssh",
      "args": [
        "-T",
        "deploy@<host>",
        "cd /opt/geo && docker compose --profile tools run --rm -T mcp"
      ]
    }
  }
}
```

На сервере в `.env` должен быть `MCP_DB_PASSWORD` (роль `mcp_reader` создаётся при старте `web`). SSH-ключ ПК должен быть в `authorized_keys` пользователя `deploy`. MCP только читает и не получает таблиц с ключами.

## 11. Чек-лист первого запуска

1. `docker compose ps`: `db`, `web`, `worker` в статусе `Up`, у `worker` и `db` — `(healthy)` (воркеру нужно около 2 минут).
2. Через туннель или Tailscale открывается админка; `curl -fsS http://127.0.0.1:8000/health` на сервере отвечает.
3. `/settings`, блок «Состояние системы»: ни одной красной строки (Telegram, LLM, диск и др.).
4. В разделе «Разработчик» отправлено тестовое уведомление, оно пришло в Telegram.
5. После переноса: в «Состоянии системы» нет ошибок про нечитаемые секреты (значит `SECRETS_KEY` и `POSTGRES_*` прежние); число каналов и постов совпадает с ПК.
6. `bash ops/backup.sh` вручную: создан `backups/geo-*.dump`, файл ушёл во внешнее хранилище (`rclone ls remote:geo-backups/`).
7. `bash ops/restore-check.sh` вручную (когда в базе уже есть посты): код 0, напечатано число постов, временный контейнер удалён (`docker ps -a`).
8. На healthchecks.io пришли пинги: воркер, бэкап и проверка восстановления в статусе «up».
9. `crontab -l` содержит три строки из раздела 8 и переменные `HC_*`; `sudo ufw status` показывает только SSH; `ss -tlnp | grep 8000` показывает `127.0.0.1:8000`.
10. На ПК воркер остановлен (`docker compose ps` не показывает `worker`), и больше не запускается.
