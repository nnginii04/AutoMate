import { Loader2, ScrollText } from 'lucide-react';
import { IntentBadge, SuccessBadge, ToolBadge } from '../common/Badge';
import { formatDateTime, formatLatency, truncateText } from '../../utils/format';

function formatTime(iso: string): string {
  try {
    return new Intl.DateTimeFormat('ko-KR', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(new Date(iso));
  } catch {
    return iso;
  }
}
import type { ExecutionLog } from '../../types/log';

type ExecutionLogTableProps = {
  logs: ExecutionLog[];
  loading: boolean;
  selectedId: number | null;
  onSelect: (log: ExecutionLog) => void;
};

export function ExecutionLogTable({
  logs,
  loading,
  selectedId,
  onSelect,
}: ExecutionLogTableProps) {
  if (loading && logs.length === 0) {
    return (
      <div className="console-card flex min-h-[200px] items-center justify-center p-6">
        <Loader2 className="h-5 w-5 animate-spin text-primary" />
        <span className="ml-2 text-sm text-secondary">Loading logs…</span>
      </div>
    );
  }

  if (logs.length === 0) {
    return (
      <div className="console-card flex min-h-[200px] flex-col items-center justify-center gap-2 p-6">
        <ScrollText className="h-5 w-5 text-muted" strokeWidth={2} />
        <p className="text-sm text-secondary">No execution logs yet.</p>
        <p className="text-xs text-muted">Run a command on the Agent page to create one.</p>
      </div>
    );
  }

  return (
    <div className="console-card overflow-hidden">
      <div className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <thead className="border-b border-border bg-surface-soft text-[11px] uppercase tracking-wide text-muted">
            <tr>
              <th className="px-4 py-2.5 font-semibold">Time</th>
              <th className="px-4 py-2.5 font-semibold">Utterance</th>
              <th className="px-4 py-2.5 font-semibold">Intent</th>
              <th className="px-4 py-2.5 font-semibold">Tool</th>
              <th className="px-4 py-2.5 font-semibold">Result</th>
              <th className="px-4 py-2.5 text-right font-semibold">Latency</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {logs.map((log) => {
              const selected = log.id === selectedId;
              return (
                <tr
                  key={log.id}
                  onClick={() => onSelect(log)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault();
                      onSelect(log);
                    }
                  }}
                  tabIndex={0}
                  aria-selected={selected}
                  className={`cursor-pointer transition-colors hover:bg-surface-soft focus:outline-none focus-visible:bg-surface-soft ${
                    selected ? 'bg-primary-soft' : ''
                  }`}
                >
                  <td className="whitespace-nowrap px-4 py-2.5 font-mono text-xs text-muted" title={formatDateTime(log.created_at)}>
                    {formatTime(log.created_at)}
                  </td>
                  <td className="min-w-[8rem] px-4 py-2.5 text-foreground" title={log.user_input}>
                    {truncateText(log.user_input, 32)}
                  </td>
                  <td className="px-4 py-2.5">
                    <IntentBadge intent={log.intent} />
                  </td>
                  <td className="px-4 py-2.5">
                    {log.tool_name ? (
                      <ToolBadge name={log.tool_name} />
                    ) : (
                      <span className="text-xs text-muted">—</span>
                    )}
                  </td>
                  <td className="px-4 py-2.5">
                    <SuccessBadge success={log.success} />
                  </td>
                  <td className="whitespace-nowrap px-4 py-2.5 text-right font-mono text-xs text-secondary">
                    {formatLatency(log.latency_ms)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
