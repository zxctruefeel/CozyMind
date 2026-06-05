# CBT Knowledge Base

Сюда складывается локальная база знаний для AI-терапевта.

Как использовать:

1. Положи книгу в проект, например в `/Users/bluebandz/Desktop/CozyMind/books/`.
2. Построй индекс:

```bash
python3 scripts/build_knowledge_index.py /path/to/book.txt
```

3. После этого появится файл `/Users/bluebandz/Desktop/CozyMind/knowledge/index.json`.
4. Бот автоматически начнёт подмешивать релевантные фрагменты книги в контекст AI-ответов.

Поддерживаемые форматы:

- `.txt`
- `.md`
- `.docx`
- `.pdf` (если установлен `pypdf`)

Опциональные переменные окружения:

- `KNOWLEDGE_INDEX_PATH` — путь к JSON-индексу
- `KNOWLEDGE_TOP_K` — сколько фрагментов брать на один ответ
- `KNOWLEDGE_MAX_SNIPPET_CHARS` — максимальная длина одного фрагмента
