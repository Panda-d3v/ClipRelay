async def create_upload(client, size, filename="example.mp4"):
    response = await client.post(
        "/uploads", json={"filename": filename, "sizeBytes": size}
    )
    assert response.status_code == 201, response.text
    assert response.headers["Location"] == f"/uploads/{response.json()['id']}"
    return response.headers["Location"]


def chunk_headers(offset, size):
    return {
        "Content-Type": "application/octet-stream",
        "Upload-Offset": str(offset),
        "Upload-Chunk-Length": str(size),
    }


async def patch(client, path, offset, body):
    return await client.patch(
        path, headers=chunk_headers(offset, len(body)), content=body
    )


async def offset(client, path):
    response = await client.head(path)
    assert response.status_code == 204
    assert response.headers["Cache-Control"] == "no-store"
    return int(response.headers["Upload-Offset"])
