# ICT Master Past-Paper Cloud Helper

Render-ready Python service for the ICT Master 0417 past-paper library.

It reuses the project's PyMuPDF question-cropping and exam-PDF pipeline while
storing files in Supabase Storage and metadata in Supabase tables.

Required Render environment variables:
- SUPABASE_URL
- SUPABASE_SERVICE_ROLE_KEY (new Supabase Secret key `sb_secret_...` works)
- SUPABASE_ANON_KEY (Supabase Publishable key)
- ALLOWED_ORIGINS
- PAST_PAPER_BUCKET=past-paper-files
- PYTHON_VERSION=3.12.7

Build command: `pip install -r cloud-helper/requirements.txt`
Start command: `python cloud-helper/app.py`
Health check: `/api/health`

Secrets are never stored in this repository.
