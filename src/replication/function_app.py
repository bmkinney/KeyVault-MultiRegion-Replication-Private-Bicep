import logging
import azure.functions as func

from replication import EXPIRY_EVENTS, parse_events, report
from runtime import boolean_setting, ensure_enabled, required, selection, worker

app = func.FunctionApp()


@app.function_name(name="Replicate")
@app.service_bus_queue_trigger(
    arg_name="message", queue_name="kv-events", connection="ServiceBusConnection"
)
def replicate(message: func.ServiceBusMessage) -> None:
    try:
        ensure_enabled()
        events = parse_events(
            message.get_body().decode("utf-8"),
            required("SOURCE_VAULT_ID"),
            required("SOURCE_VAULT_URI"),
        )
        for event in events:
            name = event["data"]["ObjectName"]
            if not selection().includes(name):
                report("excluded", secret=name)
                continue
            if event["eventType"] in EXPIRY_EVENTS:
                report(EXPIRY_EVENTS[event["eventType"]], secret=name)
            worker().sync(name)
    except Exception as error:
        # Do not log SDK response bodies, messages, or secret values.
        report("failure", stage="event", errorType=type(error).__name__)
        raise


@app.function_name(name="Reconcile")
@app.timer_trigger(
    arg_name="timer", schedule="%RECONCILIATION_SCHEDULE%",
    run_on_startup=False, use_monitor=True,
)
def reconcile(timer: func.TimerRequest) -> None:
    try:
        ensure_enabled()
        if timer.past_due:
            logging.warning('MRKV {"outcome":"timer_past_due"}')
        worker().reconcile()
    except Exception as error:
        report("failure", stage="timer", errorType=type(error).__name__)
        raise
