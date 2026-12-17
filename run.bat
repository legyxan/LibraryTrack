@echo off
cd /d "%~dp0"
python -c "import pymysql" 2>nul || (echo Install driver: pip install -r requirements.txt & pip install -r requirements.txt)
python server.py %*
pause
