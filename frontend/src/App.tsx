// The app shell: react-router route tree (D-17). Login is public;
// Dashboard/Cases/Runs/the job-drawer route require a token, redirecting to
// /login otherwise. Each later view plan (05-08/09/10) replaces its own
// route stub -- this file's route tree is what those plans build inside,
// not what they own.

import { Navigate, Outlet, Route, Routes } from "react-router";
import { useAuth } from "./hooks/useAuth";
import { Nav } from "./components/Nav";
import Login from "./routes/Login";
import Dashboard from "./routes/Dashboard";
import Cases from "./routes/Cases";
import Runs from "./routes/Runs";
import NotFound from "./routes/NotFound";

// D-17: the failed-item drawer's nested job route -- deep-linkable
// (/jobs/42), so the back button works while a job is running. Kept
// inline (not its own file): this plan's declared artifact list owns the
// route tree and shell, not the job view itself, which a later Wave 5 plan
// replaces by swapping this stub for a real component + import here.
function JobDetailStub() {
  return (
    <div className="flex flex-col gap-2 p-8">
      <h1 className="text-xl font-semibold text-zinc-900">Job detail</h1>
      <p className="text-sm font-normal text-zinc-500">
        Live progress view + failed-item drawer -- built in a later plan.
      </p>
    </div>
  );
}

function AuthenticatedLayout() {
  const { isAuthenticated } = useAuth();

  if (!isAuthenticated) {
    return <Navigate to="/login" replace />;
  }

  return (
    <div className="min-h-screen bg-white">
      <Nav />
      <main>
        <Outlet />
      </main>
    </div>
  );
}

function App() {
  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route element={<AuthenticatedLayout />}>
        <Route path="/" element={<Dashboard />} />
        <Route path="/cases" element={<Cases />} />
        <Route path="/runs" element={<Runs />} />
        <Route path="/jobs/:jobId" element={<JobDetailStub />} />
      </Route>
      <Route path="*" element={<NotFound />} />
    </Routes>
  );
}

export default App;
