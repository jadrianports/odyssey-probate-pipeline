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
import JobDetail from "./routes/JobDetail";
import NotFound from "./routes/NotFound";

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
        <Route path="/jobs/:jobId" element={<JobDetail />} />
      </Route>
      <Route path="*" element={<NotFound />} />
    </Routes>
  );
}

export default App;
