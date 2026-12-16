"""Single entry point for FileTransfer. BAT (development) and EXE (release) both start here."""
import argparse
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(prog="FileTransfer", description="서울·광주 파일 전송")
    parser.add_argument("--local", nargs="*", metavar=("서울폴더", "광주폴더"),
                        help="개발용 로컬 테스트. 폴더 두 개(서울 광주)를 직접 비교합니다. 폴더를 생략하면 기본 테스트 폴더를 씁니다.")
    parser.add_argument("--check", action="store_true", help="패키지의 런타임을 검사하고 종료합니다.")
    options = parser.parse_args(argv)
    if options.check:
        from .runtime_check import check_runtime

        check_runtime()
        return
    from . import single_instance

    slot = single_instance.acquire()  # 프로그램이 끝날 때까지 잡고 있는다
    if slot is None:
        single_instance.show_already_running()
        return
    if options.local is not None:
        if len(options.local) not in (0, 2):
            parser.error("--local에는 서울 폴더와 광주 폴더를 함께 지정하거나 모두 생략하세요.")
        from .ui.local import open_window

        seoul, gwangju = options.local or (None, None)
        open_window(gwangju, seoul)
    else:
        from .ui.login import login

        login()


if __name__ == "__main__":
    main(sys.argv[1:])
