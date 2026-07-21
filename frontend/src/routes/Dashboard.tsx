// UI-01/UI-02: the app's focal view. Visual Hierarchy (05-UI-SPEC): idle
// -> the submit form is the sole CTA and "No runs yet" stands in for a
// job's live progress; once a job is submitted the segmented bar becomes
// focal and Start Scrape disables while that job is in flight (D-22).

import { useState } from "react";
import { useAuth } from "../hooks/useAuth";
import { JobSubmitForm } from "../components/JobSubmitForm";
import { ProgressBar } from "../components/ProgressBar";
import { EmptyState } from "../components/EmptyState";

export default function Dashboard() {
  const { role } = useAuth();
  const [activeJobId, setActiveJobId] = useState<number | null>(null);
  const [jobRunning, setJobRunning] = useState(false);

  return (
    <div className="flex flex-col gap-8 p-8">
      <JobSubmitForm
        role={role}
        jobInFlight={jobRunning}
        onJobSubmitted={(jobId) => {
          setActiveJobId(jobId);
          setJobRunning(true);
        }}
      />

      {activeJobId !== null ? (
        <ProgressBar jobId={activeJobId} onTerminal={() => setJobRunning(false)} />
      ) : (
        <EmptyState heading="No runs yet" body="Submit a date range above to start one." />
      )}
    </div>
  );
}
