README - Z Cust Man ERP
========================

1) GitHub
- Create a new public repository named: z-cust-man-erp
- Do NOT add a README during creation
- Click "uploading an existing file"
- Extract this ZIP, then upload: app.py, requirements.txt, Procfile, render.yaml, .gitignore, and the frontend folder (keep frontend/index.html inside it)
- Commit message: Initial commit

2) Render - Database
- New + -> PostgreSQL
- Name: z-cust-man-db
- Database: erp_taklif
- User: postgres
- Region: Frankfurt
- Plan: Free
- Wait until Available

3) Render - Web Service
- New + -> Web Service -> connect repo z-cust-man-erp
- Name: z-cust-man-erp
- Region: Frankfurt
- Branch: main
- Runtime: Python 3
- Build Command: pip install -r requirements.txt
- Start Command: gunicorn app:app
- Plan: Free
- Advanced -> Environment Variables:
  SECRET_KEY = (any long secret)
  USE_POSTGRESQL = true
  PG_HOST = (copy from the PostgreSQL service page)
  PG_PORT = 5432
  PG_DB = erp_taklif
  PG_USER = postgres
  PG_PASSWORD = (copy from the PostgreSQL service page)

4) Open your site
https://z-cust-man-erp.onrender.com/
Login: admin / admin123
