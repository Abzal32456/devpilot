import { proxyToApi } from "@/lib/bff";

export const dynamic = "force-dynamic";

export const GET = (request: Request) => proxyToApi(request, "/api/repos");
export const POST = (request: Request) => proxyToApi(request, "/api/repos");
