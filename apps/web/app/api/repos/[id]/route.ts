import { proxyToApi, repoPath } from "@/lib/bff";

export const dynamic = "force-dynamic";

type Ctx = { params: Promise<{ id: string }> };

export const GET = async (request: Request, { params }: Ctx) =>
  proxyToApi(request, repoPath((await params).id));
export const DELETE = async (request: Request, { params }: Ctx) =>
  proxyToApi(request, repoPath((await params).id));
