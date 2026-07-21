// UI-05: the run-history view -- every prior run's engine, duration, and
// case counts, each linking into its job view (D-21). RunHistory owns the
// data fetch/empty/loading/error states; this route just hosts it and owns
// the page-level pagination offset.

import { useState } from "react";
import { RunHistory } from "../components/RunHistory";

export default function Runs() {
  const [offset, setOffset] = useState(0);

  return (
    <div className="flex flex-col gap-6 p-8">
      <h1 className="text-xl font-semibold text-zinc-900">Runs</h1>
      <RunHistory offset={offset} onOffsetChange={setOffset} />
    </div>
  );
}
