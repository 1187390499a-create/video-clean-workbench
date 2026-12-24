import json
import sys
import tkinter as tk
from tkinter import filedialog


def choose(kind):
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        if kind == "files":
            return list(filedialog.askopenfilenames(parent=root, title="添加视频",
                                                    filetypes=[("视频文件", "*.mp4 *.mov *.m4v")]))
        title = "选择视频文件夹" if kind == "folder" else "选择导出位置"
        value = filedialog.askdirectory(parent=root, title=title, mustexist=True)
        return [value] if value else []
    finally:
        root.destroy()


if __name__ == "__main__":
    print(json.dumps(choose(sys.argv[1])))
