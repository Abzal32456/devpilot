import type { User } from "@devpilot/shared-types";
import Image from "next/image";
import Link from "next/link";
import { redirect } from "next/navigation";

import { auth, signOut } from "@/auth";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { ApiError, getMe } from "@/lib/api";

export const dynamic = "force-dynamic";

export default async function DashboardPage() {
  const session = await auth();
  if (!session?.user) redirect("/login");

  let me: User | null = null;
  let apiError: string | null = null;
  try {
    me = await getMe();
  } catch (e) {
    apiError = e instanceof ApiError ? `API responded with ${e.status}` : "API is unreachable";
  }

  return (
    <main className="mx-auto max-w-3xl space-y-6 p-6">
      <header className="flex items-center justify-between">
        <h1 className="text-2xl font-semibold">DevPilot</h1>
        <form
          action={async () => {
            "use server";
            await signOut({ redirectTo: "/login" });
          }}
        >
          <Button variant="outline" size="sm" type="submit">
            Sign out
          </Button>
        </form>
      </header>

      <Card>
        <CardHeader>
          <CardTitle>Welcome, {me?.name ?? session.user.login}</CardTitle>
          <CardDescription>
            <Link href="/repos" className="underline underline-offset-2">
              Repositories
            </Link>{" "}
            — scan a repository and browse its files.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex items-center gap-4">
          {session.user.image && (
            <Image
              src={session.user.image}
              alt=""
              width={48}
              height={48}
              className="rounded-full"
            />
          )}
          <div className="text-sm">
            <div className="font-medium">@{session.user.login}</div>
            {me ? (
              <div className="text-muted-foreground">
                Connected to the API · user {me.id.slice(0, 8)}
              </div>
            ) : (
              <div role="alert" className="text-destructive">
                {apiError}
              </div>
            )}
          </div>
        </CardContent>
      </Card>
    </main>
  );
}
