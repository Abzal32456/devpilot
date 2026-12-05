import Link from "next/link";
import { redirect } from "next/navigation";

import { auth } from "@/auth";
import { ReposPanel } from "@/components/repos-panel";

export const dynamic = "force-dynamic";

export default async function ReposPage() {
  const session = await auth();
  if (!session?.user) redirect("/login");

  return (
    <main className="mx-auto max-w-3xl space-y-6 p-6">
      <header className="flex items-center justify-between">
        <h1 className="text-2xl font-semibold">Repositories</h1>
        <Link href="/dashboard" className="text-sm underline-offset-2 hover:underline">
          Dashboard
        </Link>
      </header>
      <ReposPanel />
    </main>
  );
}
