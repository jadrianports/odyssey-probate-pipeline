import { Link } from "react-router";

// 05-UI-SPEC Nav error consideration: an unknown route renders a minimal
// 404 page with a link back to the Dashboard -- no further navigation
// chrome is required here.
export default function NotFound() {
  return (
    <div className="flex min-h-screen flex-col items-center justify-center gap-2 bg-white text-center">
      <h1 className="text-xl font-semibold text-zinc-900">Page not found</h1>
      <p className="text-sm font-normal text-zinc-500">
        The page you&apos;re looking for doesn&apos;t exist.
      </p>
      <Link to="/" className="text-sm font-semibold text-indigo-600 hover:underline">
        Back to Dashboard
      </Link>
    </div>
  );
}
