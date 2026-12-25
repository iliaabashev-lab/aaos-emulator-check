"""«Чёрная дыра» для сценария туннеля: соединение принимается, ответа нет никогда.

Так выглядит раздача iPhone без мобильной сети: Wi-Fi подключён, TCP открывается,
данные не идут. Ассистент должен уйти в оффлайн по сетевому предохранителю.
"""

from __future__ import annotations

import asyncio


async def _swallow(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while await reader.read(65536):
            pass
    finally:
        writer.close()


async def serve(host: str, port: int, stop: asyncio.Event | None = None) -> None:
    server = await asyncio.start_server(_swallow, host, port)
    async with server:
        if stop is None:
            await server.serve_forever()
        else:
            await stop.wait()
