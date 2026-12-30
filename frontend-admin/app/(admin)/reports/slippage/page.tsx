"use client";

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";

import { ReportsAdminAPI } from "@/lib/api";
import { PageHeader } from "@/components/common/PageHeader";
import { DataTable, type Column } from "@/components/common/DataTable";
import { Card, CardContent } from "@/components/ui/card";
import { cn, formatINR } from "@/lib/utils";

type GroupBy = "user" | "symbol" | "user_symbol";

type Row = {
  label: string;
  user_id?: string;
  symbol?: string;
  /** Fills the slippage columns are measured over — a SUBSET of spread_fills:
   *  only fills that recorded the price the client's panel was showing. */
  fills: number;
  avg_slip: number;
  worst_slip: number;
  best_slip: number;
  /** Fills that actually carried a broker spread. */
  spread_fills: number;
  spread_value: number;
};

type Payload = {
  rows: Row[];
  totals: Row;
  days: number;
  group_by: string;
};

const GROUPS: { value: GroupBy; label: string }[] = [
  { value: "user", label: "By client" },
  { value: "symbol", label: "By script" },
  { value: "user_symbol", label: "Client + script" },
];

export default function SpreadReportPage() {
  const [days, setDays] = useState(7);
  const [groupBy, setGroupBy] = useState<GroupBy>("user");

  const { data, isFetching } = useQuery<Payload>({
    queryKey: ["admin", "slippage", days, groupBy],
    queryFn: () => ReportsAdminAPI.slippage({ days, group_by: groupBy }),
  });

  const rows = data?.rows ?? [];
  const totalSpread = data?.totals?.spread_value ?? 0;
  const totalFills = data?.totals?.spread_fills ?? 0;
  const perFill = totalFills > 0 ? totalSpread / totalFills : 0;

  const columns: Column<Row>[] = [
    {
      key: "label",
      header: groupBy === "symbol" ? "Script" : "Client",
      render: (r) =>
        r.user_id ? (
          <Link href={`/users/${r.user_id}`} className="font-medium hover:underline">
            {r.label}
          </Link>
        ) : (
          <span className="font-medium">{r.label}</span>
        ),
    },
    // Only the combined view needs its own script column; "By script" already
    // carries the symbol in the label.
    ...(groupBy === "user_symbol"
      ? [
          {
            key: "symbol",
            header: "Script",
            render: (r: Row) => <span className="font-mono text-xs">{r.symbol}</span>,
          },
        ]
      : []),
    {
      key: "spread_fills",
      header: "Fills",
      align: "right" as const,
      render: (r) => <span className="font-tabular">{r.spread_fills}</span>,
    },
    {
      key: "spread_value",
      header: "Spread earned (₹)",
      align: "right" as const,
      render: (r) => (
        <span className="font-tabular font-semibold text-buy">{formatINR(r.spread_value)}</span>
      ),
    },
    {
      key: "per_fill",
      header: "Avg / fill (₹)",
      align: "right" as const,
      render: (r) => (
        <span className="font-tabular text-muted-foreground">
          {formatINR(r.spread_fills > 0 ? r.spread_value / r.spread_fills : 0)}
        </span>
      ),
    },
    {
      key: "avg_slip",
      header: "Avg slippage",
      align: "right" as const,
      // Positive = the client got a worse price than their screen quoted.
      render: (r) => (
        <span className={cn("font-tabular", r.avg_slip > 0 ? "text-sell" : "text-buy")}>
          {r.avg_slip > 0 ? "+" : ""}
          {r.avg_slip}
        </span>
      ),
    },
    {
      key: "worst_slip",
      header: "Worst",
      align: "right" as const,
      render: (r) => <span className="font-tabular text-muted-foreground">{r.worst_slip}</span>,
    },
    {
      key: "best_slip",
      header: "Best",
      align: "right" as const,
      render: (r) => <span className="font-tabular text-muted-foreground">{r.best_slip}</span>,
    },
  ];

  return (
    <div className="space-y-4">
      <PageHeader
        title="Spread & Slippage"
        description="Broker spread earned on fills, and where those fills landed against the price the client was shown."
        actions={
          <div className="flex items-center gap-2">
            <select
              value={groupBy}
              onChange={(e) => setGroupBy(e.target.value as GroupBy)}
              className="h-9 rounded-md border border-border bg-background px-2 text-sm"
              aria-label="Group by"
            >
              {GROUPS.map((g) => (
                <option key={g.value} value={g.value}>
                  {g.label}
                </option>
              ))}
            </select>
            <select
              value={days}
              onChange={(e) => setDays(Number(e.target.value))}
              className="h-9 rounded-md border border-border bg-background px-2 text-sm"
              aria-label="Period"
            >
              <option value={1}>Today</option>
              <option value={7}>7 days</option>
              <option value={30}>30 days</option>
              <option value={90}>90 days</option>
            </select>
          </div>
        }
      />

      <div className="grid gap-3 sm:grid-cols-3">
        <Card>
          <CardContent className="p-4">
            <div className="text-[11px] uppercase tracking-wider text-muted-foreground">
              Spread earned
            </div>
            <div className="mt-1 text-2xl font-semibold tabular-nums text-buy">
              {formatINR(totalSpread)}
            </div>
            <div className="mt-1 text-[11px] text-muted-foreground">
              Whole window, not just the rows below
            </div>
          </CardContent>
        </Card>
        <Card>
          <CardContent className="p-4">
            <div className="text-[11px] uppercase tracking-wider text-muted-foreground">
              Fills with spread
            </div>
            <div className="mt-1 text-2xl font-semibold tabular-nums">{totalFills}</div>
            <div className="mt-1 text-[11px] text-muted-foreground">
              {data?.totals?.fills ?? 0} of them also measured for slippage
            </div>
          </CardContent>
        </Card>
        <Card>
          <CardContent className="p-4">
            <div className="text-[11px] uppercase tracking-wider text-muted-foreground">
              Avg per fill
            </div>
            <div className="mt-1 text-2xl font-semibold tabular-nums">{formatINR(perFill)}</div>
            <div className="mt-1 text-[11px] text-muted-foreground">
              Spread earned ÷ fills with spread
            </div>
          </CardContent>
        </Card>
      </div>

      <DataTable
        columns={columns}
        rows={rows}
        keyExtractor={(r) => `${r.user_id ?? ""}:${r.symbol ?? r.label}`}
        loading={isFetching && !data}
        empty="No measured fills yet in this window."
        tableClassName="w-max"
      />

      <div className="space-y-1 text-xs text-muted-foreground">
        <p>
          <span className="font-medium text-foreground">Spread earned</span> is the half-spread
          this platform added to a fill, counted on both sides: a BUY books above the market price
          and a SELL below it, and both are earnings. It covers MARKET fills only — a LIMIT or SL-M
          order books at the client&apos;s own price, and a bracket SL/TP exits at exactly the
          trigger they set, so no spread is taken on those.
        </p>
        <p>
          <span className="font-medium text-foreground">Positive slippage</span> means the client
          got a worse price than quoted: paid more buying, received less selling. It can only be
          measured on fills that recorded what the order panel was showing, so those three columns
          cover fewer fills than the money columns.
        </p>
      </div>
    </div>
  );
}
