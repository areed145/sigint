# Using Sigint from agents

The MCP server gives an agent these tools:

* **Detection:** profile data, detect anomalies, and forecast time to setpoint.
* **Analysis:** discover the process, infer running condition, QC a tag mapping, run virtual well tests, assess a
  control loop, compute alarm KPIs, analyse alarm floods, project remaining life, and account for deferment.
* **What is wrong, and what is watched for:** list the open events (alerts), read one and why it fired, and list the alarms that are set.
  The answers are those of the [operations API](../reference/rest.md).
* **Persistent monitors:** create, process, info, drift, label, maintenance, list and delete.

Over stdio an agent may use all of them. Over HTTP, an agent with [its own token](sign-in.md) may use the first three groups and look at
monitors, but not change one: creating, processing, labeling, maintenance and deleting are refused.

A typical loop for an autonomous monitoring agent:

1. **Onboard an asset.** Call `discover_process` on a week of data with some movement in it, and
   `qc_tag_mapping` on its AF mapping. Report the problems found, and create monitors from `suggested_monitors`.
2. **Every cycle.** Call `process_monitor` with the new data. Open alerts include the top contributing tags.
3. **On an alert.**
   - Read it with `event_info`, and why it fired with `explain_event`.
   - Pull a wider window and call `detect_anomalies` or `assess_control_loop` on the suspects.
   - Check `forecast_setpoint` for time to alarm.
   - Write a short note for the operator.
4. **Feedback.** Use `label_event` when an operator confirms or rejects an alert, and `add_maintenance_window` for
   planned work. Thresholds can then be re-tuned.

Tool results are structured JSON with explicit uncertainty fields, such as `informed`, `p_within_horizon` and
`confidence`. An agent should pass these on rather than present estimates as facts.
