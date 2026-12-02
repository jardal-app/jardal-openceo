---
type: reference
description: Misión MIS-8C06FB6C cerrada 2026-11-18 (acceptance met, 11 objetivos); continuación MIS-F57E67A6
---

# Misión reanudada (2026-11-16, orden del Owner)

- MIS-8C06FB6C (jardal-erp, shell TASK-2026-00493): `status=active` en Mongo desde 2026-11-16T13:21Z. Pausa 2026-11-15 levantada.
- Seguidores con `autorun=true` por API (funnel despierta dispatcher): #836 Proyecto en marcha, #837 Mi trabajo en cola tras #836.
- Auth (2026-11-16): cuenta local `admin` obsoleta renombrada a `admin-local-legacy` (respaldo /tmp/admin-user-backup.json); admin mapeado por ERP con is_admin restaurado (el mapeo lo deja en false en cada login — hallazgo motor).
- Deuda nombrada: reaper de ejecutores al resolver el ticket (DeadlineWatch solo avisa); login ERP choca con cuentas locales del mismo username.


## Cierre (verificado 2026-11-28)
- MIS-8C06FB6C (TASK-2026-00493): cerrada 2026-11-18, acceptance met (11 objetivos); grupo de negocio Completed desde 2026-11-22.
- MIS-F57E67A6 (TASK-2026-00897, continuación UI): cerrada 2026-11-27 21:27Z, acceptance met (8 objetivos), execution completed; su grupo de negocio aún figura Open 85% (resto pendiente de alineación, como pasó con la anterior).


## Pausa MIS-21F25400 (orden del Owner 2026-12-01)
- Misión trading (shell TASK-2026-01025) en PAUSA hasta renovar suscripción Claude (pago vencido; planner Tier S rechazado).
- No crear ni ejecutar trabajo Tier S en la misión hasta aviso de reanudación. Al renovar: reanudar TASK-2026-01028 (1074 R1/G2); despliegue A-04 ya autorizado 2026-11-30; 1077 tras 1074. Progreso al pausar: 50% (4/8: 1076, 1078, 1079, 1080).
