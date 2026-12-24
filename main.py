import argparse
import json
import sys

from videolab.media import DEFAULT_JOBS, MediaError, export, input_files, inspect, map_batch, require_editable


def region(value):
    try:
        coords = tuple(int(part) for part in value.split(","))
        if len(coords) == 4:
            return coords
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("区域格式为 x,y,w,h，单位为像素。")


def cli(argv):
    if argv and argv[0] not in {"gui", "scan", "patch", "clean", "repair", "slim", "--help", "-h"}:
        argv = ["clean", *argv]
    parser = argparse.ArgumentParser(description="视频清理台 · 本地 MP4 / MOV / M4V 工具")
    subs = parser.add_subparsers(dest="mode")
    gui = subs.add_parser("gui", help="打开本地操作界面")
    gui.add_argument("paths", nargs="*")
    gui.add_argument("--no-browser", action="store_true")
    gui.add_argument("--port", type=int, default=0)
    gui.add_argument("--lan", action="store_true", help="允许同一局域网的手机扫码连接")
    gui.add_argument("--lan-address", help="指定手机连接使用的电脑局域网 IP")
    labels = {"scan": "只读扫描", "patch": "只做等长补丁", "clean": "重封装清理元数据",
              "repair": "处理指定画面区域", "slim": "重编码压缩"}
    for name, label in labels.items():
        sub = subs.add_parser(name, help=label)
        sub.add_argument("paths", nargs="+", help="一个或多个视频或文件夹")
        sub.add_argument("--jobs", type=int, choices=range(1, 5), default=DEFAULT_JOBS)
        sub.add_argument("--deep", action="store_true", help="额外扫描样本索引、SEI、画面及音频")
        if name != "scan":
            sub.add_argument("-o", "--output", default="output", help="输出目录")
            sub.add_argument("--export-to-source", action="store_true", help="输出至源视频所在目录的 repaired 子目录")
            aux = sub.add_mutually_exclusive_group()
            aux.add_argument("--drop-aux", action="store_true", default=True, help="重封装时移除附加轨道、封面和章节（默认）")
            aux.add_argument("--keep-aux", action="store_false", dest="drop_aux", help="尝试保留附加轨道、封面和章节")
            sub.add_argument("--dry-run", action="store_true", help="只列出待处理文件")
        if name in {"repair", "slim"}:
            sub.add_argument("--crf", type=int, default=18 if name == "repair" else 24)
        if name == "repair":
            sub.add_argument("--wm", choices=["delogo", "blur", "fill"], default="delogo")
            sub.add_argument("--wm-region", type=region, action="append", required=True)
    args = parser.parse_args(argv)
    if args.mode in {None, "gui"}:
        from videolab.server import serve
        address = getattr(args, "lan_address", None)
        serve(getattr(args, "paths", []), not getattr(args, "no_browser", False), getattr(args, "port", 0),
              getattr(args, "lan", False) or bool(address), address)
        return 0
    paths = input_files(args.paths)
    if not paths:
        raise MediaError("没有找到支持的影片文件。")
    if getattr(args, "dry_run", False):
        print(json.dumps([str(path) for path in paths], ensure_ascii=False, indent=2))
        return 0

    def action(path):
        try:
            report = inspect(path, deep=args.deep)
            if args.mode == "scan":
                return report
            require_editable(report, args.mode in {"repair", "slim"})
            regions = [[x / report["width"], y / report["height"], w / report["width"], h / report["height"]]
                       for x, y, w, h in getattr(args, "wm_region", [])]
            destination = path.parent / "repaired" if args.export_to_source else args.output
            result = export(path, report, destination, mode=args.mode, regions=regions,
                            crf=getattr(args, "crf", 18), method=getattr(args, "wm", "delogo"), drop_aux=args.drop_aux)
            return {"input": str(path), **result}
        except (MediaError, OSError, ValueError) as error:
            return {"input": str(path), "error": str(error)}

    results = map_batch(paths, args.jobs, action)
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return int(any("error" in result for result in results))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    try:
        sys.exit(cli(sys.argv[1:]))
    except (MediaError, OSError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
