# KN5 → Automobilista 2 (Integración directa en `ams2kit`, sin Blender)

Esta carpeta contiene una copia independiente y funcional de `ams2kit` con la **integración completa de porteo directo desde archivos `.kn5` de Assetto Corsa** (priorizando la **Opción B: conversión directa en Python puro sin Blender**), manteniendo intacto el `ams2kit` original.

## Qué incluye

- **Subpaquete `ams2kit/kn5/`**:
  - `kn5_read.py`: parser binario completo de `.kn5` (versiones **v5** y **v6**) + **detector automático de encriptación CSP** (`acd.checksum`, texturas PNG dummy de <1 KB, entropía de *winding*).
  - `ac_data.py`: lector opcional de la carpeta `data/` de Assetto Corsa (`lights.ini`, `lods.ini`, `car.ini`, `suspensions.ini`, `tyres.ini`, `engine.ini`, `power.lut`, `drivetrain.ini`, `analog_instruments.ini`).
  - `kn5_classify.py`: clasificador semántico en 4 niveles (`overrides` → `data/*.ini` → jerarquía AC `WHEEL_*`/`DISC_*`/`SUSP_*`/`COCKPIT_HR/LR`/`STEER_HR/LR`/`ARROW_*`/`WIPER*` → shaders Kunos + heurística espacial), detección automática **LHD/RHD**, medición de batalla/vías/neumáticos y estimación de cámara de cabina.
  - `kn5_materials.py` + mejoras en `ams2kit/textures.py` y `ams2kit/materials.py`: conversión nativa de mapas Kunos (`txDiffuse`, `txMaps` R=Spec/G=Gloss/B=Refl, `txNormal`, `txDetail`, `txEmissive`) a `.mtx` XML de AMS 2 y texturas **DDS comprimidas DXT1/DXT5** (en NumPy puro, con *passthrough* directo de DDS ya válidos y *radial blur* sintético para llantas girando).
  - `kn5_decimate.py`: decimador espacial rápido en NumPy puro para generar `LODB`, `LODC` y `LODD` sin Blender.
  - `kn5_geometry.py`: transformación exacta AC `(x, y, z)` → AMS 2 `(x, y, -z)`, inversión de *winding*, normalización UV (`v_meb = v_kn5 + 1.0`), tangentes/binormales Lengyel con orden intercambiado de AMS 2 (`TANGENT = dP/dv`, `BINORMAL = dP/du`), **particionamiento automático ≤ 60.000 vértices por `.meb`** (sin perder geometría en coches de 500k–1M triángulos), inyección de `light_id` en `TEXCOORD4`, síntesis de billboards `LIGHTGLOWS_F/R_LODA.meb`, morphs `_dmg.meb` y sombra ambiental `*_ambsh.dds`.
  - `kn5_vhf.py`: generador de `.vhf`, `*_cockpit.vhf`, `.rcf` para exportación *standalone*, más parches quirúrgicos (`vhf_append_objects`, `vhf_update_steering_matrix`) para proyectos `ams2kit` basados en donante.
  - `kn5_build.py`: orquestadores `convert_standalone()` (cero donante, cero Blender) y `build_for_project()` (integrado en `ams2kit/build.py`, `cockpit.py` y `tyres.py`).
  - `kn5_to_blend.py`: puente opcional para exportar `.kn5` → `.blend` en convención `ams2kit` `(x, -z, y)` si se desea retoque visual en Blender.
- **UI Web integrada**: pestaña **"Assetto Corsa .kn5 (Direct, no Blender)"** en `ModelView.vue` (ya compilada en `ams2kit/ui/static/`), con diagnóstico instantáneo, alerta de cifrado CSP, botón para aplicar dimensiones a Specs y tabla editable de overrides de shaders.
- **Mejoras del núcleo**: soporte en `meb_read.py` para `ibuf flags != 0` (mods comunitarios como `Porsche 992 Road`) y edición de posición ocular `+0x88` en `cockpit.py`.

---

## Uso rápido

### 1. Modo Standalone (sin AMS 2 instalado, sin donante, sin Blender)
Inspeccionar un `.kn5` (detecta si está encriptado, shaders, ruedas, luces, LHD/RHD):
```powershell
python kn5_to_ams2.py inspect "C:\ruta\al\coche.kn5"
```

Convertir directamente a una carpeta mod de AMS 2 (`.meb`, `_dmg.meb`, `.mtx`, `.dds` DXT1/DXT5, `.vhf`, `_cockpit.vhf`, `.rcf`, `_ambsh.dds`):
```powershell
python kn5_to_ams2.py convert "C:\ruta\al\coche.kn5" ".\salida_mod" --name mi_coche
```
Opciones útiles:
- `--ac-dir "C:\ruta\carpeta_coche_ac"`: lee `data/lights.ini`, `lods.ini`, `car.ini`, `tyres.ini`, `analog_instruments.ini`.
- `--max-tex 2048`: limita resolución máxima de texturas recodificadas (default `2048`, `0` = original).
- `--bake-detail`: hornea `txDetail` de AC en el difuso de carrocería/carbono.
- `--encrypt-pos`: cifra el stream `POSITION0` (formato 20) si vas a empacar los `.meb` en un `.bff`.
- `--no-lods`: genera solo `LODA` (más rápido para pruebas).

### 2. Modo integrado con `ams2kit` (UI Web o CLI)
Abrir la interfaz web local:
```powershell
python -m ams2kit ui
```
En la pestaña **Model → Assetto Corsa .kn5 (Direct, no Blender)**: pegá la ruta del `.kn5`, pulsá **1. Inspect .kn5**, opcionalmente aplicá dimensiones a Specs, ajustá cualquier shader y pulsá **2. Build directly from .kn5**. Luego continuá con **Build → Doctor → Install** como en cualquier proyecto de `ams2kit`.

O por línea de comandos sobre un proyecto `ams2kit`:
```powershell
python -m ams2kit import-kn5 "C:\ruta\al\proyecto" "C:\ruta\al\coche.kn5" --apply-specs
python -m ams2kit build "C:\ruta\al\proyecto"
```

## Pruebas automáticas

```powershell
python -m unittest tests.test_kn5 -v
```
