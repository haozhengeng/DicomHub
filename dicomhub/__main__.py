"""支持 ``python -m dicomhub`` 启动，与 ``dicomhub`` 命令行为一致。"""

from .cli import main

if __name__ == "__main__":
    main()
