import { NextRequest, NextResponse } from "next/server";

import { getBackendAccessToken } from "@/lib/server/backend-auth";
import { BACKEND_BASE } from "@/lib/server/backend";

// Backend origin comes from BACKEND_URL (see @/lib/server/backend).

export async function DELETE(
  req: NextRequest,
  ctx: { params: Promise<{ id: string }> },
) {
  const { id } = await ctx.params;
  const headers: Record<string, string> = {};
  const access = await getBackendAccessToken(req);
  if (access) headers["authorization"] = `Bearer ${access}`;

  try {
    const res = await fetch(`${BACKEND_BASE}/api/documents/${id}`, {
      method: "DELETE",
      headers,
    });
    const text = await res.text();
    return new NextResponse(text, {
      status: res.status,
      headers: { "Content-Type": "application/json" },
    });
  } catch {
    return NextResponse.json({ error: "backend_unreachable" }, { status: 502 });
  }
}
