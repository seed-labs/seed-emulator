"use strict";

// Compose 启动时提供实际项目名，包括通过 docker compose -p 选择的名称。
const project = process.env.A64_MAP_PROJECT;
if (!project) {
    throw new Error("地图后端缺少当前 Compose 项目名称 A64_MAP_PROJECT");
}

// 固定版本的地图后端共用此 CommonJS 模块。两个视图均从这里读取节点和网络。
const { DockerRuntimeClient } = require("/usr/src/app/backend/bin/runtime/docker-runtime.js");
for (const method of ["listNodes", "listNetworks"]) {
    const list = DockerRuntimeClient.prototype[method];
    if (typeof list !== "function") {
        throw new Error(`地图后端缺少 DockerRuntimeClient.${method}，请核对镜像版本`);
    }
    DockerRuntimeClient.prototype[method] = async function (...args) {
        const items = await list.apply(this, args);
        return items.filter(item => item.labels["com.docker.compose.project"] === project);
    };
}
