"""Read local Smart Control diagnostics and reproduce one archived decision."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from types import ModuleType
import zlib

# Load the pure planner modules without executing the HA integration entry point.
package = ModuleType('_nibe_offline')
package.__path__ = [str(Path(__file__).resolve().parents[1] / 'custom_components' / 'nibe_f750')]
sys.modules[package.__name__] = package
from _nibe_offline.replay import replay


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('diagnostics', type=Path, help='Downloaded Home Assistant diagnostics JSON')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--list', action='store_true', help='List plan IDs and UTC times')
    group.add_argument('--plan', help='Plan ID to replay, defaulting to the newest plan')
    parser.add_argument('--outcomes', action='store_true', help='Include the separate live control and pump reports')
    args = parser.parse_args()
    try:
        document = json.loads(args.diagnostics.read_text(encoding='utf-8'))
        archive = document.get('data', document)
        archive = archive.get('decision_replays', archive)
        entries = archive.get('plans')
        if not entries:
            parser.error('No replayable plans in this file. Download diagnostics after a new successful plan.')
        if args.list:
            for entry in entries:
                at = datetime.fromtimestamp(entry['at'], timezone.utc).isoformat()
                print(at, entry['plan_id'], entry['planner'], 'v' + entry['version'])
            return 0
        item = entries[-1] if not args.plan else next((e for e in entries if e['plan_id'] == args.plan), None)
        if item is None:
            parser.error('Plan ID not found in this file. Use --list to see available plans.')
        result = replay(item)
        if args.outcomes:
            result['recorded_outcomes'] = archive.get('outcomes', {}).get(item['plan_id'], {})
        print(json.dumps(result, indent=2, allow_nan=False))
        return 0 if result['matches'] else 1
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, zlib.error) as error:
        parser.error(str(error))


if __name__ == '__main__':
    sys.exit(main())
