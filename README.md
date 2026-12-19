# BasuniAI

Discord-сервер как государство: органы власти — это ИИ-боты, и они действуют **только по закону сервера**, который записан в каналах категории «право».

| Роль | Что делает |
|---|---|
| **Старейшина** | принимает заявки граждан с ПМЖ (референдум, гражданская инициатива по ст. 19, законопроект) и передаёт их в суд; консультирует по закону; решает дела, которые суд вернул; следит за легитимностью действий в служебных каналах |
| **Судья** (ИИ) | голосует по делам вместе с живыми судьями; решение — двумя судьями единогласно |
| **Совет** (3 бота) | обсуждает и голосует «За»/«Против»; одобренные решения исполняет на сервере (роли, каналы, муты, баны…) с защитой от разрушительных действий |
| Прокурор, КПП | в разработке |

Путь дела: **заявка → старейшина → суд → совет → исполнение**. Подробнее — в [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Установка

```powershell
python -m venv basuni
.\basuni\Scripts\Activate.ps1      # Linux/macOS: source basuni/bin/activate
pip install -r requirements.txt
```

1. Скопируй `.env.example` в `.env`, впиши `OPENAI_API_KEY` и токены ботов (`DISCORD_TOKEN_ELDER`, `DISCORD_TOKEN_COUNCIL_1..3`, `DISCORD_TOKEN_JUDGE`).
2. В `config/default.yaml` укажи `guild_id`, ID каналов и ролей, выбери `enabled_roles`.
3. В Discord Developer Portal у каждого бота включи **Message Content** и **Server Members** intents.

Подробный чек-лист — [docs/CONFIG_CHECKLIST.md](docs/CONFIG_CHECKLIST.md).

## Запуск

```powershell
python main.py
```

Все боты из `enabled_roles` стартуют в одном процессе. БД (SQLite `data/basuni.db`) создаётся и мигрирует автоматически.

## Тесты

```powershell
pip install -r requirements-dev.txt
python -m pytest -q
```

Тесты не ходят ни в Discord, ни в OpenAI: используются фейки и in-memory SQLite. Ручная проверка на сервере — [docs/TEST_CHECKLIST.md](docs/TEST_CHECKLIST.md).

## Настройка поведения

- **Промпты** — `prompts/<роль>_system.md`. Характеры совета — `prompts/council_N_system.md`.
- **Суд** — блок `court:` (срок, число судей, что делать при одобрении или разногласии; после срока голосует старейшина).
- **Апелляции и прецеденты** — блоки `appeals:` и `precedents:`; сроки и повторы канцелярии — `office:`.
- **Модели** — `llm.model`, а для отдельной роли — `roles.<роль>.model`.
- **Защита исполнения** — блок `council:`.

Статус и планы — [docs/STATUS.md](docs/STATUS.md).
