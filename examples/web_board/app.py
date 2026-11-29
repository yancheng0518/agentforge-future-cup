"""项目监控台由维护者编写，供 AgentForge 在 Docker 隔离环境中导入和运行。"""
import os
from flask import Flask, jsonify

app = Flask(__name__)


@app.get('/health')
def health():
    return jsonify({'status': 'ok'})


@app.get('/')
def index():
    return '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>项目监控台</title><h1>项目监控台</h1></html>'


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=int(os.environ.get('PORT', '8080')), debug=False, use_reloader=False)
