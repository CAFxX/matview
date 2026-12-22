#!/bin/sh
# usage: [PYTHON=path/to/python] run_my.sh ENGINE PORT TAG
E=$1; D=127.0.0.1:$2; T=$3; W=$(dirname "$0"); PY=${PYTHON:-python}
FAST=active_customer_labels,sensor_range,customer_order_stats,account_totals,daily_event_counts,department_headcount,views_per_hour
export EFFB_SLOW=2 EFFB_VIEWSKIP=20000
[ -n "$ALL" ] && $PY $W/effbench.py $E $D 10000 none all $W/res/$T.jsonl
$PY $W/effbench.py $E $D 10000 generated ${GENVIEWS:-all} $W/res/$T.jsonl
for r in 1 2; do
 $PY $W/effbench.py $E $D 10000 none $FAST $W/res/${T}_il.jsonl
 $PY $W/effbench.py $E $D 10000 generated $FAST $W/res/${T}_il.jsonl
 $PY $W/effbench.py $E $D 10000 abl:my_noprobe $FAST $W/res/${T}_il.jsonl
 $PY $W/effbench.py $E $D 10000 abl:my_guardfirst+my_onecmp $FAST $W/res/${T}_il.jsonl
 $PY $W/effbench.py $E $D 10000 hand views_per_hour,customer_totals $W/res/${T}_il.jsonl
done
$PY $W/effbench.py $E $D 10000 abl:my_nolock sensor_range,customer_totals $W/res/${T}_lock.jsonl
$PY $W/effbench.py $E $D 100000 none $FAST $W/res/$T.jsonl
$PY $W/effbench.py $E $D 100000 generated $FAST $W/res/$T.jsonl
echo DONE
