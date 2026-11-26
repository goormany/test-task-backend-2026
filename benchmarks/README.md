
## Запуск

Нужны Linux, зависимости проекта из `pyproject.toml` и отдельная тестовая
PostgreSQL с правом создания схемы. Каждый запуск создаёт свою временную
для замера схему, наполняет её и удаляет в конце.
Используйте БД, выделенную для бенчмарка.

```bash
export SYNC_BENCH_DATABASE_URL='postgresql+pg8000://bench:bench@localhost:5432/bench'
uv run python -m benchmarks.sync_baseline --customers 200 --leads 500
for sample in 1 2 3; do
  uv run python -m benchmarks.sync_baseline --customers 1000 --leads 2500
done > baseline-1000-2500.jsonl
```

Если затраты приемлемы, тот же сценарий можно запустить с
`--customers 20000 --leads 50000`. Размер синтетического поля payload
по умолчанию составляет 1024 байта и задаётся через `--payload-bytes`.
Для подключения через Unix-сокет также подходит URL вида
`postgresql+pg8000://bench@/bench?unix_sock=/var/run/postgresql/.s.PGSQL.5432`.

## Метрики и сравнение

| Поле | Как считается |
|---|---|
| `elapsed_seconds` | Время полного прохода, включая чистку и генерацию записей. Создание схемы, начальная загрузка и проверка результата исключены. |
| `sql_executions`, `sql_by_verb` | Вызовы SQL на уровне курсора SQLAlchemy, всего и по типам. Один вызов executemany учитывается как один вызов курсора. |
| `connection_commits` | COMMIT на соединении SQLAlchemy. Вызов ORM commit без транзакции через соединение сюда не попадает. |
| `process_peak_rss_before_mib`, `process_peak_rss_after_mib` | Максимальный RSS Python-процесса с момента его запуска. Первое значение включает подготовку фикстуры, второе учитывает также синхронизацию. Память PostgreSQL измеряется отдельно. |
