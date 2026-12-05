import { FILE_QUERY, proxyToApi, repoPath } from "@/lib/bff";

export const dynamic = "force-dynamic";

export const GET = async (request: Request, { params }: { params: Promise<{ id: string }> }) =>
  proxyToApi(request, repoPath((await params).id, "/files"), { forwardQuery: FILE_QUERY });
