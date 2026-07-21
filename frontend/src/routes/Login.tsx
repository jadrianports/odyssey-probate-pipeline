// A real POST /token screen (D-23): the demo credentials are printed on
// the form itself, consistent with Phase 4 D-02's deliberately-weak-and-
// labeled posture -- printing them is the honest move, not a leak. Also
// consumes D-25's session-expired redirect (?reason=expired) and D-27's
// inline server-detail error surfacing.

import { type FormEvent, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { useNavigate, useSearchParams } from "react-router";
import { login } from "../api/auth";
import { ApiError } from "../api/client";
import { useAuth } from "../hooks/useAuth";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { Label } from "../components/ui/label";
import { Card, CardContent, CardHeader } from "../components/ui/card";
import { InlineError } from "../components/InlineError";

const DEMO_CREDENTIAL_HINT = "Demo: admin/admin (admin) or viewer/viewer (read-only)";
const SESSION_EXPIRED_MESSAGE = "Your session expired. Log in again.";

export default function Login() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { login: storeToken } = useAuth();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");

  const mutation = useMutation({
    mutationFn: () => login(username, password),
    onSuccess: (result) => {
      storeToken(result.access_token);
      navigate("/", { replace: true });
    },
  });

  const expired = searchParams.get("reason") === "expired";
  const bothFieldsFilled = username.trim() !== "" && password.trim() !== "";
  const canSubmit = bothFieldsFilled && !mutation.isPending;

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit) {
      return;
    }
    mutation.mutate();
  }

  const errorDetail =
    mutation.error instanceof ApiError
      ? mutation.error.message
      : mutation.error
        ? "Something went wrong"
        : null;

  return (
    <div className="flex min-h-screen items-center justify-center bg-white px-4">
      <Card className="w-full max-w-sm border-zinc-200">
        <CardHeader>
          <h1 className="text-xl font-semibold text-zinc-900">Log in</h1>
        </CardHeader>
        <CardContent>
          {expired ? (
            <p
              role="alert"
              className="mb-4 rounded-md border border-red-600/30 bg-red-600/5 px-3 py-2 text-sm font-normal text-red-600"
            >
              {SESSION_EXPIRED_MESSAGE}
            </p>
          ) : null}
          <form onSubmit={handleSubmit} className="flex flex-col gap-4">
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="username">Username</Label>
              <Input
                id="username"
                name="username"
                required
                autoComplete="username"
                value={username}
                onChange={(event) => setUsername(event.target.value)}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="password">Password</Label>
              <Input
                id="password"
                name="password"
                type="password"
                required
                autoComplete="current-password"
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>
            <p className="text-xs font-semibold text-zinc-500">{DEMO_CREDENTIAL_HINT}</p>
            {errorDetail ? <InlineError message={`Couldn't log in: ${errorDetail}`} /> : null}
            <Button
              type="submit"
              disabled={!canSubmit}
              className="bg-indigo-600 text-white hover:bg-indigo-700 focus-visible:ring-indigo-600/40"
            >
              {mutation.isPending ? "Logging in..." : "Log In"}
            </Button>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}
