import { proxyToApi, repoPath } from "@/lib/bff";

export const dynamic = "force-dynamic";

export const POST = async (request: Request, { params }: { params: Promise<{ id: string }> }) =>
  proxyToApi(request, repoPath((await params).id, "/scan"));
