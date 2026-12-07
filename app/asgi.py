"""uvicorn 入口：python -m app.asgi"""
from .main import create_app

app = create_app()
