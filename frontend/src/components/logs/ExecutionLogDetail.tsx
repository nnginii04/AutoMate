import type { ReactNode } from 'react';
import { FileSearch, Loader2, X } from 'lucide-react';
import { IntentBadge, SuccessBadge, ToolBadge } from '../common/Badge';
import { JsonViewer } from '../common/JsonViewer';
import { formatDateTime, formatLatency } from '../../utils/format';
import type { ExecutionLog } from '../../types/log';

type ExecutionLogDetailProps = {
  log: ExecutionLog | null;
  loading: boolean;
  onClose: () => void;
};

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div>
      <p className="mb-1.5 text-[11px] font-semibold text-secondary">{title}</p>
      {children}
    </div>
  );
}

export function ExecutionLogDetail({ log, loading, onClose }: ExecutionLogDetailProps) {
  if (!log) {
    return (
      <div className="console-card flex min-h-[200px] flex-col items-center justify-center gap-2 p-6">
        <FileSearch className="h-5 w-5 text-muted" strokeWidth={2} />
        <p className="text-sm text-secondary">Select a log to see its details.</p>
      </div>
    );
  }

  return (
    <div className="console-card max-h-[80vh] overflow-y-auto p-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <p className="console-label">Log #{log.id}</p>
          <p className="mt-0.5 text-xs text-muted">{formatDateTime(log.created_at)}</p>
        </div>
        <div className="flex items-center gap-2">
          {loading && <Loader2 className="h-4 w-4 animate-spin text-primary" />}
          <button
            type="button"
            onClick={onClose}
            aria-label="Close detail"
            className="rounded-md p-1 text-muted hover:bg-surface-soft hover:text-foreground"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      </div>

      <p className="mt-3 text-[15px] font-semibold text-foreground">&ldquo;{log.user_input}&rdquo;</p>
      <p className="mt-1.5 text-sm leading-relaxed text-secondary">{log.final_response}</p>

      <div className="mt-3 flex flex-wrap gap-1.5">
        <IntentBadge intent={log.intent} />
        {log.tool_name && <ToolBadge name={log.tool_name} />}
        <SuccessBadge success={log.success} />
        <span className="ml-auto font-mono text-xs text-secondary">{formatLatency(log.latency_ms)}</span>
      </div>
      {log.failure_reason && <p className="mt-2 text-xs text-danger">{log.failure_reason}</p>}

      <div className="mt-4 space-y-3">
        <Section title="Slots">
          <JsonViewer data={log.slots} maxHeight="8rem" />
        </Section>
        {log.tool_arguments && (
          <Section title="Tool arguments">
            <JsonViewer data={log.tool_arguments} maxHeight="8rem" />
          </Section>
        )}
        {log.tool_result && (
          <Section title="Tool result">
            <JsonViewer data={log.tool_result} maxHeight="10rem" />
          </Section>
        )}
        <Section title="Vehicle state snapshot">
          <JsonViewer data={log.vehicle_state_snapshot} maxHeight="12rem" />
        </Section>
      </div>
    </div>
  );
}
