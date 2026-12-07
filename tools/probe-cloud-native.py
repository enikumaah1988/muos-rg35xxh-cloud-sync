"""SDL2 描画・日本語フォント・入力・同期エンジン連携のホスト試験。"""
import argparse
import ctypes as c
from pathlib import Path
from tempfile import mkdtemp
import shutil
import sys

from PIL import Image, ImageDraw, ImageFont

from cloud_app import demo_app

WIDTH, HEIGHT = 640, 480
CONTROLLER_DOWN = 0x651
KEY_DOWN = 0x300


class ControllerEvent(c.Structure):
    _fields_ = [("kind", c.c_uint32), ("timestamp", c.c_uint32), ("device", c.c_int32),
                ("button", c.c_uint8), ("state", c.c_uint8), ("padding", c.c_uint16)]


class KeyboardEvent(c.Structure):
    _fields_ = [("kind", c.c_uint32), ("timestamp", c.c_uint32), ("window", c.c_uint32),
                ("state", c.c_uint8), ("repeat", c.c_uint8), ("padding", c.c_uint16),
                ("scancode", c.c_int32)]


class Event(c.Union):
    _fields_ = [("kind", c.c_uint32), ("controller", ControllerEvent), ("key", KeyboardEvent),
                ("padding", c.c_uint8 * 56), ("alignment", c.c_void_p)]


def sdl_api(path):
    api = c.CDLL(path)
    pointer, number = c.c_void_p, c.c_int
    specs = {
        "SDL_Init": (number, [c.c_uint32]),
        "SDL_Quit": (None, []),
        "SDL_GetError": (c.c_char_p, []),
        "SDL_CreateWindow": (pointer, [c.c_char_p, number, number, number, number, c.c_uint32]),
        "SDL_DestroyWindow": (None, [pointer]),
        "SDL_GetWindowSurface": (pointer, [pointer]),
        "SDL_CreateRGBSurfaceFrom": (pointer, [pointer, number, number, number, number] + [c.c_uint32] * 4),
        "SDL_FreeSurface": (None, [pointer]),
        "SDL_UpperBlit": (number, [pointer, pointer, pointer, pointer]),
        "SDL_UpdateWindowSurface": (number, [pointer]),
        "SDL_PushEvent": (number, [c.POINTER(Event)]),
        "SDL_PollEvent": (number, [c.POINTER(Event)]),
    }
    for name, (returns, arguments) in specs.items():
        method = getattr(api, name)
        method.restype, method.argtypes = returns, arguments
    return api


def check(api, valid):
    if not valid:
        raise RuntimeError(api.SDL_GetError().decode(errors="replace"))


def command(event):
    if event.kind == CONTROLLER_DOWN:
        return {11: "up", 12: "down", 0: "accept", 1: "back"}.get(event.controller.button)
    if event.kind == KEY_DOWN and not event.key.repeat:
        return {82: "up", 81: "down", 4: "accept", 5: "back"}.get(event.key.scancode)
    return None


def draw(api, window, font, focus, status):
    frame = Image.new("RGBA", (WIDTH, HEIGHT), "#131f2a")
    canvas = ImageDraw.Draw(frame)
    canvas.text((26, 25), "Cloud Sync — 日本語表示試験", fill="white", font=font)
    canvas.text((26, 82), status, fill="#9af0c8", font=font)
    for index, text in enumerate(("現在の状態", "架空データを同期")):
        top = 145 + 68 * index
        canvas.rounded_rectangle((25, top, 614, top + 57), radius=9,
                                 fill="#255344" if focus == index else "#283849")
        canvas.text((43, top + 11), text, fill="white", font=font)
    canvas.text((26, 421), "↑↓ 選択      A 決定      B 戻る", fill="#b3c7d5", font=font)
    pixels = c.create_string_buffer(frame.tobytes())
    source = api.SDL_CreateRGBSurfaceFrom(pixels, WIDTH, HEIGHT, 32, WIDTH * 4,
                                          0x000000FF, 0x0000FF00, 0x00FF0000, 0xFF000000)
    check(api, source)
    try:
        surface = api.SDL_GetWindowSurface(window)
        check(api, surface)
        check(api, api.SDL_UpperBlit(source, None, surface, None) == 0)
        check(api, api.SDL_UpdateWindowSurface(window) == 0)
    finally:
        api.SDL_FreeSurface(source)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdl", default="libSDL2-2.0.so.0")
    parser.add_argument("--font", required=True, type=Path)
    parser.add_argument("--rclone", required=True, type=Path)
    args = parser.parse_args()
    font = ImageFont.truetype(str(args.font), 25)
    api = sdl_api(args.sdl)
    check(api, api.SDL_Init(0x20 | 0x2000) == 0)
    window = None
    try:
        window = api.SDL_CreateWindow(b"Cloud Sync", 0, 0, WIDTH, HEIGHT, 0)
        check(api, window)
        temporary = Path(mkdtemp(prefix="cs-native-"))
        try:
            app = demo_app(temporary, args.rclone.resolve(strict=True))
            key = next(iter(app.scopes))
            app.toggle(key)
            app.set_online(True)
            focus, done = 0, False
            draw(api, window, font, focus, "初回未同期")
            for button in (11, 12, 12, 0, 1):
                event = Event()
                event.controller.kind, event.controller.button = CONTROLLER_DOWN, button
                check(api, api.SDL_PushEvent(c.byref(event)) == 1)
            event = Event()
            while api.SDL_PollEvent(c.byref(event)):
                value = command(event)
                if value in ("up", "down"):
                    focus = (focus + (1 if value == "down" else -1)) % 2
                elif value == "accept" and focus == 1:
                    app.start(key, "sync")
                    app.worker.join(15)
                    if app.worker.is_alive():
                        app.shutdown(5)
                        raise RuntimeError("同期ワーカーが終了しませんでした")
                    if app.state()["job"]["result"] != "ok":
                        raise RuntimeError("同期結果を確認できません")
                    draw(api, window, font, focus, "同期・照合完了")
                    done = True
                elif value == "back":
                    break
            if not done or value != "back":
                raise RuntimeError("方向・決定・戻るの入力を確認できません")
        except Exception:
            print(f"Cloud Sync 保全先: {temporary}", file=sys.stderr)
            raise
        else:
            shutil.rmtree(temporary)
        print("PASS SDL2 640×480、日本語、上下・A/Bイベント、隔離エンジンとの接続")
    finally:
        if window:
            api.SDL_DestroyWindow(window)
        api.SDL_Quit()


if __name__ == "__main__":
    main()
