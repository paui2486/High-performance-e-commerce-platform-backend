#!/bin/bash
# usage: run.sh <label> <class> <users> <host> [secs]
D=$(cd "$(dirname "$0")" && pwd); OUT=${OUT:-$D/results}; mkdir -p $OUT; L=$1; C=$2; U=$3; H=$4; T=${5:-30}
docker stats --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' > $OUT/stats_$L.txt &
SP=$!
locust -f $D/bench.py $C --headless -u $U -r $U -t ${T}s --host $H --csv $OUT/$L --only-summary --loglevel WARNING >/dev/null 2>&1
kill $SP
python3 - "$OUT" "$L" <<'PY'
import csv,sys,collections,re
d,l=sys.argv[1:]
for r in csv.DictReader(open(f"{d}/{l}_stats.csv")):
    if r["Name"]=="Aggregated": continue
    print(f"{l:22} {r['Name']:24} reqs={r['Request Count']:>6} fail={r['Failure Count']:>5} rps={float(r['Requests/s']):7.1f} p50={r['50%']:>5} p95={r['95%']:>5} p99={r['99%']:>5} max={float(r['Max Response Time']):.0f}")
cpu=collections.defaultdict(list)
for line in open(f"{d}/stats_{l}.txt"):
    line=re.sub(r'\x1b\[[0-9;]*[A-Za-z]','',line).strip()
    p=line.split()
    if len(p)>=2 and p[1].endswith('%'):
        try: cpu[p[0]].append(float(p[1][:-1]))
        except: pass
print("   CPU avg%: " + ", ".join(f"{k.replace('docker-','').replace('-1','')}={sum(v[2:])/max(len(v[2:]),1):.0f}" for k,v in sorted(cpu.items()) if v))
PY
