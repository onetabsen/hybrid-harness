"""Read the running snapshot only. Closing this window does not send STOP."""
import sys
import time
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parent))
from review import status


def line(s):
    if 'metrics' not in s:
        return 'OFFLINE · жду первый снимок'
    m,p=s['metrics'],s['planner']
    return (f"{s['stamp'][11:19]} МСК {s['status']} {s['age_s']}с | "
            f"HTTP {m['in_flight']}/30 пик с usage {m['peak_200_usage']} "
            f"вместе {m['seconds_30_success']}с среднее {m['mean_completed_http']} | "
            f"ответов {m['with_usage']} из них loop {s['after_seed']} | "
            f"Codex {p['active']} на разбор {p['waiting_analysis']} "
            f"выдано {p['issued']} готовы {p['ready']} | "
            f"пауза {s['cooldown_s']}с {p['last_error'] or ''}")


if __name__=='__main__':
    try:
        while True:
            try:
                print(line(status()),flush=True)
            except (OSError,ValueError,KeyError):
                print("Снимок недоступен. Проверьте STATUS.cmd.",flush=True)
            time.sleep(5)
    except KeyboardInterrupt:
        pass
