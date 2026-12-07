"""归因探针：gptoss 的 5k decode 为什么会从 53.3 变成 107？

假设 A：旧值 53.3 是**测量污染** —— bench_speed 按 flash→gptoss 的顺序跑，
flash 刚做完 15k prompt（把 104 GiB 权重全 page-in 到 Metal），紧接着测 gptoss，
统一内存带宽被残留占用，gptoss 的 decode 被拖到 53。
假设 B：gptoss 侧配置/实现真的变了（ctx、版本），与负载无关。

判别：干净态测一次 → 用 flash 15k 制造内存压力 → 立刻复测 → 静置后再复测。
若 A 成立：干净态 ~107，压力后骤降，静置后回到 ~107。
若 B 成立：三次都在 ~107（或都在 ~53）。

用法：python3 probe_gptoss_after_flash.py
"""
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import bench_live as B  # noqa: E402

OUT = pathlib.Path(__file__).parent / "probe-gptoss-53.json"


def one(tag):
    r = B.ollama_native("gptoss")          # 5k prompt
    sys_avail = B.sys_avail_gib()
    print("  %-22s dec=%6s pre=%7s  pt=%s ct=%s  sys_avail=%.2f GiB" % (
        tag, r["decode_up"], r["prefill_up"], r["prompt_tokens"],
        r["completion_tokens"], sys_avail or 0), flush=True)
    return {"tag": tag, "decode": r["decode_up"], "prefill": r["prefill_up"],
            "sys_avail_gib": sys_avail}


def main():
    rows = []
    print("基线 sys_avail=%.2f GiB" % (B.sys_avail_gib() or 0), flush=True)
    rows.append(one("1 干净态"))

    print("制造压力：flash 15k prompt ×1 …", flush=True)
    f = B.call("flash", max_tokens=200, chars=30000)
    print("  flash pt=%s ct=%s dec=%s ttft=%ss" % (
        f["prompt_tokens"], f["completion_tokens"], f["decode_wall"], f["ttft_s"]), flush=True)
    rows.append(one("2 flash15k 之后立刻"))

    print("静置 25s 等内存回落 …", flush=True)
    time.sleep(25)
    rows.append(one("3 静置 25s 后"))

    print("再压一次（flash 15k ×2），紧接复测 …", flush=True)
    for _ in range(2):
        B.call("flash", max_tokens=200, chars=30000)
    rows.append(one("4 双次 15k 后"))

    json.dump({"schema": 1, "probe": rows,
               "hypothesis": "A=测量污染 / B=配置或实现变化"},
              open(OUT, "w"), indent=2, ensure_ascii=False)
    print("\nsaved", OUT, flush=True)
    print("\n判读：若 1 与 3 高、2 与 4 低 → 假设 A（前序负载污染）；"
          "若全程一致 → 假设 B。", flush=True)


if __name__ == "__main__":
    main()
