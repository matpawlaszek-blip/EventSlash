using System.Collections.Generic;
using UnityEngine;

namespace EventSlash
{
    /// <summary>
    /// Renders visual blade/hand markers and trails over the event camera view
    /// corresponding to the detected active hand motion clusters.
    /// In 1v1 Duel Mode, Player 1's blades glow Azure-Cyan and Player 2's blades glow Coral-Gold,
    /// matching trails strictly within each player's own ID so crossing hands never swap colors.
    /// </summary>
    public class SlashTrailVisualizer : MonoBehaviour
    {
        public Camera targetCamera;
        public float planeZ = -1.2f;
        public int maxTrails = 4;
        public Color trailColor = new Color(0.15f, 0.95f, 1.0f, 0.9f);

        private readonly List<TrailRenderer> _trails = new List<TrailRenderer>();
        private readonly List<int> _trailPlayerIds = new List<int>();
        private readonly List<SlashCluster> _clusters = new List<SlashCluster>();
        private Shader _trailShader;

        private void Start()
        {
            if (targetCamera == null) targetCamera = Camera.main;

            _trailShader = Shader.Find("Sprites/Default");
            if (_trailShader == null) _trailShader = Shader.Find("Universal Render Pipeline/Unlit");

            int initialTrailCount = Mathf.Max(4, maxTrails);
            EnsureTrailCapacity(initialTrailCount);
        }

        private void EnsureTrailCapacity(int requiredCount)
        {
            while (_trails.Count < requiredCount)
            {
                int idx = _trails.Count;
                GameObject tObj = new GameObject($"HandBladeTrail_{idx}");
                tObj.transform.SetParent(transform, false);

                TrailRenderer tr = tObj.AddComponent<TrailRenderer>();
                tr.time = 0.22f;
                tr.minVertexDistance = 0.08f;
                tr.startWidth = 0.24f;
                tr.endWidth = 0.02f;
                tr.numCapVertices = 4;
                tr.numCornerVertices = 4;
                tr.emitting = false;

                if (_trailShader != null)
                {
                    Material mat = new Material(_trailShader);
                    mat.color = Color.white;
                    if (mat.HasProperty("_BaseColor")) mat.SetColor("_BaseColor", Color.white);
                    tr.material = mat;
                }

                ApplyPlayerGradient(tr, 0);
                _trails.Add(tr);
                _trailPlayerIds.Add(-1);
            }
        }

        private static void ApplyPlayerGradient(TrailRenderer tr, int playerId)
        {
            Gradient grad = new Gradient();
            if (playerId == 2)
            {
                // Player 2: Blazing Coral-Red to Gold katana blade
                grad.SetKeys(
                    new[]
                    {
                        new GradientColorKey(new Color(1.00f, 0.78f, 0.18f), 0.0f),
                        new GradientColorKey(new Color(1.00f, 0.24f, 0.12f), 1.0f)
                    },
                    new[]
                    {
                        new GradientAlphaKey(0.94f, 0.0f),
                        new GradientAlphaKey(0.0f, 1.0f)
                    }
                );
            }
            else if (playerId == 1)
            {
                // Player 1: Radiant Cyan to Deep Azure katana blade
                grad.SetKeys(
                    new[]
                    {
                        new GradientColorKey(new Color(0.25f, 0.98f, 1.00f), 0.0f),
                        new GradientColorKey(new Color(0.05f, 0.45f, 1.00f), 1.0f)
                    },
                    new[]
                    {
                        new GradientAlphaKey(0.94f, 0.0f),
                        new GradientAlphaKey(0.0f, 1.0f)
                    }
                );
            }
            else
            {
                // Solo Mode: Classic Electric Cyan katana blade
                grad.SetKeys(
                    new[]
                    {
                        new GradientColorKey(new Color(0.3f, 1.0f, 1.0f), 0.0f),
                        new GradientColorKey(new Color(0.1f, 0.6f, 1.0f), 1.0f)
                    },
                    new[]
                    {
                        new GradientAlphaKey(0.9f, 0.0f),
                        new GradientAlphaKey(0.0f, 1.0f)
                    }
                );
            }
            tr.colorGradient = grad;
        }

        private void LateUpdate()
        {
            if (EventCameraManager.Instance == null || targetCamera == null)
                return;

            EventCameraManager.Instance.GetActiveClusters(_clusters);

            int clusterCount = _clusters.Count;
            if (clusterCount == 0)
            {
                for (int i = 0; i < _trails.Count; i++)
                {
                    _trails[i].emitting = false;
                }
                return;
            }

            EnsureTrailCapacity(clusterCount + 2);

            Vector3[] targetPositions = new Vector3[clusterCount];
            float worldHeight = 10.0f;
            float worldWidth = worldHeight * targetCamera.aspect;
            for (int c = 0; c < clusterCount; c++)
            {
                SlashCluster sc = _clusters[c];
                Vector3 wp = new Vector3(
                    (sc.viewportPos.x - 0.5f) * worldWidth,
                    (sc.viewportPos.y - 0.5f) * worldHeight,
                    planeZ
                );
                targetPositions[c] = wp;
            }

            bool[] trailUsed = new bool[_trails.Count];
            bool[] clusterAssigned = new bool[clusterCount];

            // 1. Match each cluster to the nearest already-emitting trail belonging to the SAME playerId
            for (int c = 0; c < clusterCount; c++)
            {
                int pid = _clusters[c].playerId;
                int bestTrail = -1;
                float bestDist = 2.8f;
                for (int t = 0; t < _trails.Count; t++)
                {
                    if (trailUsed[t] || !_trails[t].emitting || _trailPlayerIds[t] != pid)
                        continue;
                    float d = Vector3.Distance(_trails[t].transform.position, targetPositions[c]);
                    if (d < bestDist)
                    {
                        bestDist = d;
                        bestTrail = t;
                    }
                }

                if (bestTrail >= 0)
                {
                    trailUsed[bestTrail] = true;
                    clusterAssigned[c] = true;
                    TrailRenderer tr = _trails[bestTrail];
                    tr.transform.position = Vector3.Lerp(tr.transform.position, targetPositions[c], 0.68f);
                    tr.emitting = true;
                }
            }

            // 2. Assign any remaining clusters to unused trails and set their player color gradient
            for (int c = 0; c < clusterCount; c++)
            {
                if (clusterAssigned[c])
                    continue;

                int pid = _clusters[c].playerId;
                for (int t = 0; t < _trails.Count; t++)
                {
                    if (trailUsed[t])
                        continue;

                    trailUsed[t] = true;
                    clusterAssigned[c] = true;
                    TrailRenderer tr = _trails[t];
                    tr.emitting = false;
                    if (_trailPlayerIds[t] != pid)
                    {
                        ApplyPlayerGradient(tr, pid);
                        _trailPlayerIds[t] = pid;
                    }
                    tr.transform.position = targetPositions[c];
                    tr.Clear();
                    tr.emitting = true;
                    break;
                }
            }

            // 3. Disable trails that were not matched this frame
            for (int t = 0; t < _trails.Count; t++)
            {
                if (!trailUsed[t])
                {
                    _trails[t].emitting = false;
                }
            }
        }
    }
}
