import os
from app.main import app


def get_api_port() -> int:
    raw_port = os.environ.get('NOVA_API_PORT', '8765')
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as error:
        raise ValueError('NOVA_API_PORT must be a valid TCP port between 1024 and 65535.') from error
    if not 1024 <= port <= 65535:
        raise ValueError('NOVA_API_PORT must be a valid TCP port between 1024 and 65535.')
    return port


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(app, host='127.0.0.1', port=get_api_port())
