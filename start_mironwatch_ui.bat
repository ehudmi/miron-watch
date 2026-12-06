@echo off
cd /d C:\Github\miron-watch
start "" /min "C:\Github\miron-watch\.venv\Scripts\python.exe" -m streamlit run "C:\Github\miron-watch\app.py" --server.headless true --server.port 8501