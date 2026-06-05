# CozyMind

CozyMind is an early-stage Telegram-based mental health self-support bot.

The project combines AI-assisted CBT/ACT-based guidance, anxiety tracking, symptom journaling, and weekly PDF summaries to help users better understand their mental state and self-support routines.

## Core Features

- AI-powered mental health support assistant
- CBT/ACT-based guidance
- Anxiety level tracking
- Symptom journal
- Weekly PDF summaries
- Telegram bot interface
- Database-backed user state and history
- Privacy-focused architecture

## OpenAI API Usage

OpenAI API is used for structured AI conversations, CBT/ACT-oriented self-support guidance, diary analysis, weekly summaries, and safety-aware response handling.

## Safety & Privacy

CozyMind is not a replacement for therapy, diagnosis, emergency care, or professional medical advice.

The project is designed as a structured self-support tool. It avoids clinical diagnosis, encourages users to seek professional help when needed, and uses safety-oriented response logic for high-risk messages.

Sensitive data such as anxiety levels, symptom journals, therapy-style messages, crisis events, payments, and weekly summaries must be handled with privacy-first architecture. API keys, tokens, production databases, logs, and user-generated reports are excluded from this public repository.

## Status

The project is currently in early development and has not been publicly launched yet. The repository is prepared for validation, security review, and early user testing.

## Local Setup

1. Create a virtual environment.
2. Install dependencies:

```bash
pip install -r requirements.txt
```

3. Copy `.env.example` to `.env` and fill in your local keys.
4. Initialize the database using `database/schema.sql` or the project database initialization logic.
5. Run the bot:

```bash
python bot.py
```
