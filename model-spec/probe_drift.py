#!/usr/bin/env python3
"""probe_drift.py —— 判定「越跑越慢」是否可逆。

背景：bench_truth 的 15k 档出现单调下降（gptoss 84 → 55.6 → 50.9，各泳道同步下滑
约 20–40%），而同刻可用内存 99 GiB、压缩内存仅 3.8 GiB，非内存压力。
两种可能：
  A. 时间性（热/功耗）——静置后应恢复；
  B. 累积性（KV / cache / 分片驻留）——静置不恢复，只有重启 lane 才恢复。

方法：同一条泳道连续 8 次 5k 请求 → 静置 240s → 再 3 次。序列本身给出答案。
"""
import json
import statistics
import sys
import time

sys.path.insert(0, "/Users/claw/.ollama-token-gateway/model-spec")
import bench_truth as B


def series(key, n, tag="5k"):
    chars = dict((t, c) for t, c, _ in B.SIZES)["5k"]
    out = []
    for i in range(n):
        avail = B.sys_avail_gib()
        r = B.stream_call(key, B.build_prompt(chars), 120)
        out.append({"i": i, "dec": r["decode_tps"], "pre": r["prefill_tps"],
                    "ttft_s": round((r["ttft_ms"] or 0) / 1000, 2),
                    "avail": avail})
        print("  #%02d dec=%6.1f pre=%7.1f ttft=%5.1fs avail=%5.1f GiB" % (
            i, r["decode_tps"], r["prefill_tps"], (r["ttft_ms"] or 0) / 1000, avail or 0),
            flush=True)
    return out


def main():
    key = "gptoss"
    print("== 阶段 1：连续 8 次 5k（观察单调性）", flush=True)
    a = series(key, 8)
    print("\n静置 240s …", flush=True)
    time.sleep(240)
    print("\n== 阶段 2：静置后再 3 次（观察可逆性）", flush=True)
    b = series(key, 3)

    dec_a = [x["dec"] for x in a]
    print("\n阶段1 dec: %s" % dec_a)
    print("阶段2 dec: %s" % [x["dec"] for x in b])
    print("阶段1 末 3 次中位 = %.1f；阶段2 中位 = %.1f；恢复 %+.1f%%" % (
        statistics.median(dec_a[-3:]), statistics.median([x["dec"] for x in b]),
        (statistics.median([x["dec"] for x in b]) / statistics.median(dec_a[-3:]) - 1) * 100))
    print("判定：阶段2 明显高于阶段1 末段 → 时间性（热/功耗），可恢复；"
          "否则 → 累积性（需重启 lane 才恢复）", flush=True)
    json.dump({"a": a, "b": b}, open("/tmp/drift.json", "w"), indent=1)


if __name__ == "__main__":
    main()
